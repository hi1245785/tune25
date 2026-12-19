#!/usr/bin/env python3
"""
tune25 - a clean, ad-free music player for the music files on your computer.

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
import hashlib
import io
import json
import os
import queue
import random
import shutil
import subprocess
import tempfile
import re
import sys
import webbrowser
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import html
import unicodedata

APP_NAME = "tune25"
APP_VERSION = "1.3.17"
UPDATE_VERSION_URL = "https://raw.githubusercontent.com/hi1245785/tune25/main/VERSION"
UPDATE_RAW = "https://raw.githubusercontent.com/hi1245785/tune25/main/tune25.py"
UPDATE_LAUNCHER = "https://raw.githubusercontent.com/hi1245785/tune25/main/run_tune25.bat"
DATA_FILE = os.path.join(os.path.expanduser("~"), ".litemusic", "data.json")  # keeps existing library and playlists
DOWNLOAD_DIR = os.path.join(os.path.expanduser("~"), "Music", "tune25")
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
BG = "#080A16"
PANEL = "#121A30"
SIDE = "#0B1122"
BAR = "#090E1D"
FIELD = "#1B2945"
SEL = "#2A3E68"
HOVER = "#1C3152"
NAV_SEL = "#1C3158"
FG = "#F5F7FF"
MUTED = "#9BAAC7"
ACCENT = "#9B7BFF"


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
# Lyrics lookup (LRCLIB first, Lyrics.ovh as a plain-text fallback)
# --------------------------------------------------------------------------
def _http_json(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": "tune25/1.0 (lyrics lookup)"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", errors="replace"))


def fetch_lyrics(title, artist):
    """Return (lyrics text, synced LRC or None, source label)."""
    title = (title or "").strip()
    artist = (artist or "").strip()
    if not title:
        raise ValueError("This song has no title information.")
    params = urllib.parse.urlencode({"track_name": title, "artist_name": artist})
    try:
        data = _http_json("https://lrclib.net/api/get?" + params)
        if isinstance(data, dict):
            synced = data.get("syncedLyrics") or ""
            plain = data.get("plainLyrics") or ""
            if synced or plain:
                return (plain or synced), (synced or None), "LRCLIB"
    except Exception:
        pass
    try:
        query = urllib.parse.urlencode({"q": (artist + " " + title).strip()})
        results = _http_json("https://lrclib.net/api/search?" + query)
        if isinstance(results, list):
            for item in results:
                synced = item.get("syncedLyrics") or ""
                plain = item.get("plainLyrics") or ""
                if synced or plain:
                    return (plain or synced), (synced or None), "LRCLIB"
    except Exception:
        pass
    if artist:
        try:
            path = urllib.parse.quote(artist, safe="") + "/" + urllib.parse.quote(title, safe="")
            data = _http_json("https://api.lyrics.ovh/v1/" + path)
            lyrics = data.get("lyrics", "") if isinstance(data, dict) else ""
            if lyrics.strip():
                return lyrics.strip(), None, "Lyrics.ovh"
        except Exception:
            pass
    raise LookupError("We couldn't find lyrics for this song.")


def parse_lrc(value):
    lines = []
    for raw in (value or "").splitlines():
        stamps = re.findall(r"\[(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\]", raw)
        lyric = re.sub(r"\[\d{1,2}:\d{2}(?:\.\d{1,3})?\]", "", raw).strip()
        for mm, ss, frac in stamps:
            ms = int((frac or "0").ljust(3, "0")[:3])
            lines.append((int(mm) * 60 + int(ss) + ms / 1000.0, lyric))
    return sorted(lines)


# --------------------------------------------------------------------------
# Downloading a direct link to an audio file
# --------------------------------------------------------------------------
class DownloadError(Exception):
    pass


def embedded_cover_bytes(path):
    """Read embedded album artwork from common Mutagen audio tag formats."""
    try:
        import mutagen
        media = mutagen.File(path)
        if media is None:
            return None
        pictures = getattr(media, "pictures", None)
        if pictures:
            return pictures[0].data
        tags = getattr(media, "tags", None)
        if tags:
            for key in tags.keys():
                frame = tags[key]
                if hasattr(frame, "data") and isinstance(frame.data, (bytes, bytearray)):
                    return bytes(frame.data)
                if str(key).lower() == "covr" and frame:
                    return bytes(frame[0])
    except Exception:
        pass
    return None


def check_link(url):
    """Returns (True, cleaned_url) or (False, message for the user)."""
    url = (url or "").strip()
    low = url.lower()
    if "spotify.com" in low or low.startswith("spotify:"):
        return False, (
            "Spotify songs are copy-protected, so tune25 can't download them.\n\n"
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
    req = urllib.request.Request(url, headers={"User-Agent": "tune25/1.0"})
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
                                    "so tune25 can't play it.")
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
        self.settings = {}
        self.shuffle = False
        self.repeat = "off"
        self.queue = []        # paths in the order of the list they were started from
        self.order = []        # indexes into queue, in play order
        self.pos = -1          # position inside self.order
        self._undo_state = None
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
                    entry = dict(v)
                    entry.update({
                        "title": str(v.get("title", "")) or self._name(k),
                        "artist": str(v.get("artist", "")),
                        "length": _clamp(v.get("length", 0), 0, 10 ** 6, 0.0),
                    })
                    self.meta[k] = entry

        pls = d.get("playlists", {})
        if isinstance(pls, dict):
            for name, items in pls.items():
                if isinstance(items, list):
                    self.playlists[str(name)] = list(
                        dict.fromkeys(p for p in items if isinstance(p, str))
                    )

        self.volume = _clamp(d.get("volume", 0.8), 0.0, 1.0, 0.8)
        self.settings = d.get("settings", {}) if isinstance(d.get("settings", {}), dict) else {}
        self.shuffle = d.get("shuffle") is True
        rep = d.get("repeat", "off")
        self.repeat = rep if rep in REPEAT_MODES else "off"

    def save(self):
        data = {
            "library": self.library,
            "meta": self.meta,
            "playlists": self.playlists,
            "volume": self.volume,
            "settings": self.settings,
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

    def _remember_undo(self):
        """Keep one in-session snapshot so the last removal can be reversed."""
        self._undo_state = {
            "library": list(self.library),
            "meta": {p: dict(m) for p, m in self.meta.items()},
            "playlists": {n: list(items) for n, items in self.playlists.items()},
        }

    def undo_last_removal(self):
        """Restore the library and playlists from the most recent removal."""
        if self._undo_state is None:
            return False
        state = self._undo_state
        self.library = list(state["library"])
        self.meta = {p: dict(m) for p, m in state["meta"].items()}
        self.playlists = {n: list(items) for n, items in state["playlists"].items()}
        self._undo_state = None
        self.save()
        return True

    def remove_from_library(self, paths):
        gone = set(paths)
        if not gone:
            return
        self._remember_undo()
        self.library = [p for p in self.library if p not in gone]
        for p in gone:
            self.meta.pop(p, None)
        for name in self.playlists:
            self.playlists[name] = [p for p in self.playlists[name] if p not in gone]
        self.save()

    def delete_all_library(self):
        """Remove every library track (not the audio files on disk)."""
        if not self.library:
            return 0
        count = len(self.library)
        self._remember_undo()
        self.library = []
        self.meta = {}
        for name in self.playlists:
            self.playlists[name] = []
        self.save()
        return count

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

    def up_next(self):
        """Return the next track in the active (including shuffled) play order."""
        if not self.order or self.pos < 0:
            return None
        nxt = self.pos + 1
        if nxt < len(self.order):
            return self.queue[self.order[nxt]]
        if self.repeat == "all" and self.order:
            return self.queue[self.order[0]]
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
        # Use live widget dimensions so resizing never shifts the click position.
        w = max(1, self.c.winfo_width() - 2 * self.PAD)
        return min(1.0, max(0.0, (float(x) - self.PAD) / w))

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
        mid = max(1, c.winfo_height()) // 2
        x = self.PAD + self.frac * max(0, w - 2 * self.PAD)
        c.delete("all")
        # A shared studio-style rail for both playback position and volume.
        c.create_line(self.PAD, mid, max(self.PAD, w - self.PAD), mid,
                      fill=FIELD, width=6, capstyle="round")
        if x > self.PAD:
            c.create_line(self.PAD, mid, x, mid, fill=ACCENT, width=6, capstyle="round")
            c.create_oval(x - 5, mid - 5, x + 5, mid + 5,
                          fill=ACCENT, outline="", width=0)
        c.create_oval(x - 7, mid - 7, x + 7, mid + 7,
                      fill=FG, outline=ACCENT, width=2)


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
        liked_name = next((n for n in self.core.playlists if n.casefold() == "my liked songs"), None)
        self.liked_playlist = liked_name or "my liked songs"
        if liked_name is None:
            self.core.playlists[self.liked_playlist] = []
            self.core.save()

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
        self._kworb_streams = {}
        self._kworb_loaded = False
        self._kworb_refreshing = False
        self._kworb_q = queue.Queue()

        self.root = tk.Tk()
        self._album_photo_cache = {}
        self._wallpaper_photo = None
        self._wallpaper_source = None
        self._wallpaper_label = None
        self._wallpaper_resize_job = None
        self._wallpaper_photos = {}
        self._lyrics_q = queue.Queue()
        self._load_appearance_settings()
        self._build()
        self._previous_palette = {key: globals()[key] for key in
                                  ("BG", "PANEL", "SIDE", "BAR", "FIELD", "SEL",
                                   "HOVER", "NAV_SEL", "FG", "MUTED", "ACCENT")}
        self.root.update_idletasks()
        self._apply_wallpaper_image()
        self.root.bind("<Configure>", self._schedule_wallpaper_resize, add="+")
        self.root.after(100, self._poll_lyrics)
        self._load_kworb_cache()
        self._start_kworb_sync()
        self.audio.set_volume(self.core.volume)
        self.vol.set(self.core.volume)
        self.vol_value.configure(text="%d%%" % round(self.core.volume * 100))
        self._refresh_nav()
        self._refresh_list()
        self._refresh_buttons()
        self.root.after(1800, lambda: self.check_for_updates(automatic=True))
        if not self.core.library:
            self.status("Welcome! Click “Add folder” to load your music.", 20000)

    def _show_update_options(self, latest_version=None, available=False, error=None):
        win = self.tk.Toplevel(self.root)
        win.title("tune25 updates")
        win.configure(bg=PANEL)
        win.resizable(False, False)
        win.transient(self.root)
        win.grab_set()
        win.geometry("470x245")
        tk = self.tk
        tk.Label(win, text="◈  UPDATE CENTER", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=24, pady=(22, 8))
        if error:
            heading = "Couldn't check the update server"
            detail = shorten(error, 150)
        elif available:
            heading = "tune25 %s is ready" % latest_version
            detail = "Okay installs the new release. Force update downloads the latest file again, even if the version already matches."
        else:
            heading = "You're up to date"
            detail = "You're already on tune25 %s. You can still force-download the current release." % APP_VERSION
        tk.Label(win, text=heading, bg=PANEL, fg=FG,
                 font=("Segoe UI", 17, "bold")).pack(anchor="w", padx=24)
        tk.Label(win, text=detail, bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 9), wraplength=420, justify="left").pack(
                     anchor="w", padx=24, pady=(7, 18))
        buttons = tk.Frame(win, bg=PANEL)
        buttons.pack(fill="x", padx=24, pady=(0, 20))
        def okay():
            win.destroy()
            if available and not error:
                self.install_update()
        def force():
            win.destroy()
            self.install_update()
        tk.Button(buttons, text="OKAY", command=okay, bg=FIELD, fg=FG,
                  activebackground=SEL, activeforeground=FG, relief="flat",
                  bd=0, padx=24, pady=11, cursor="hand2",
                  font=("Segoe UI", 9, "bold")).pack(side="left")
        tk.Button(buttons, text="FORCE UPDATE  ↻", command=force, bg=ACCENT,
                  fg="#071014", activebackground=ACCENT, activeforeground="#071014",
                  relief="flat", bd=0, padx=20, pady=11, cursor="hand2",
                  font=("Segoe UI", 9, "bold")).pack(side="right")

    def check_for_updates(self, automatic=False, force=False):
        """Check GitHub, then offer Okay and Force Update in the same dialog."""
        if getattr(self, "_update_checking", False):
            return
        self._update_checking = True

        def worker():
            latest_version = None
            error = None
            try:
                req = urllib.request.Request(
                    UPDATE_VERSION_URL + "?t=" + str(int(time.time())),
                    headers={"User-Agent": "tune25-updater",
                             "Cache-Control": "no-cache", "Pragma": "no-cache"}
                )
                with urllib.request.urlopen(req, timeout=12) as response:
                    latest_version = response.read().decode("utf-8").strip()
                if not latest_version:
                    raise ValueError("The version file was empty.")
            except Exception as exc:
                error = str(exc)

            def finish():
                self._update_checking = False
                if latest_version:
                    self._latest_update_version = latest_version
                available = bool(latest_version and latest_version != APP_VERSION)
                if error:
                    if not automatic:
                        self._show_update_options(error=error)
                elif available or not automatic:
                    self._show_update_options(latest_version, available=available)
            try:
                self.root.after(0, finish)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def force_update(self):
        """Compatibility method: force the latest published source download."""
        self.install_update()

    def install_update(self):
        """Stage a verified source download, then replace the script after exit."""
        if sys.platform != "win32":
            self.mb.showinfo("Update", "The automatic updater is currently configured for Windows.", parent=self.root)
            return
        app_dir = os.path.dirname(os.path.abspath(__file__))
        launcher = os.path.join(app_dir, "run_tune25.bat")
        if not os.path.isfile(launcher):
            self.mb.showerror("Update failed", "Couldn't find run_tune25.bat beside tune25.py.", parent=self.root)
            return
        helper = os.path.join(tempfile.gettempdir(), "tune25_update.bat")
        pid = os.getpid()
        # The helper waits for this app to exit, downloads to a temporary file,
        # keeps a backup, swaps the script, and relaunches the normal launcher.
        # Cache-bust GitHub's raw CDN so older clients cannot reinstall a cached release.
        cache_tag = str(int(time.time()))
        raw = UPDATE_RAW + "?t=" + cache_tag
        launcher_raw = UPDATE_LAUNCHER + "?t=" + cache_tag
        expected_version = getattr(self, "_latest_update_version", APP_VERSION)
        script_path = os.path.join(app_dir, "tune25.py")
        launcher_backup = os.path.join(app_dir, "run_tune25_previous.bat")
        ps_script = os.path.join(tempfile.gettempdir(), "tune25_update.ps1")
        # Keep PowerShell in its own file. Embedding nested quotes inside
        # cmd.exe's -Command string corrupted the version check on Windows.
        helper_text = (
            "@echo off\r\n"
            "setlocal\r\n"
            f'set "APP_PID={pid}"\r\n'
            f'set "APP_DIR={app_dir}"\r\n'
            f'set "SCRIPT={script_path}"\r\n'
            f'set "LAUNCHER={launcher}"\r\n'
            f'set "LAUNCHER_BACKUP={launcher_backup}"\r\n'
            f'set "PS_SCRIPT={ps_script}"\r\n'
            f'set "TUNE25_RAW={raw}"\r\n'
            f'set "TUNE25_LAUNCHER_RAW={launcher_raw}"\r\n'
            f'set "TUNE25_VERSION_RAW={UPDATE_VERSION_URL}?t={cache_tag}"\r\n'
            f'set "TUNE25_EXPECTED_VERSION={expected_version}"\r\n'
            'set "NEW=%TEMP%\\\\tune25_new.py"\r\n'
            'set "NEW_LAUNCHER=%TEMP%\\\\tune25_new.bat"\r\n'
            'set "BACKUP=%APP_DIR%\\\\tune25_previous.py"\r\n'
            ':waitloop\r\n'
            'tasklist /FI "PID eq %APP_PID%" 2>NUL | find "%APP_PID%" >NUL\r\n'
            'if not errorlevel 1 (timeout /t 1 /nobreak >NUL & goto waitloop)\r\n'
            'powershell -NoProfile -ExecutionPolicy Bypass -File "%PS_SCRIPT%"\r\n'
            'if errorlevel 1 pause\r\n'
            'del "%~f0"\r\n'
        )
        ps_text = r"""
$ErrorActionPreference = 'Stop'
try {
    $headers = @{ 'Accept' = 'application/vnd.github+json'; 'User-Agent' = 'tune25-updater'; 'Cache-Control' = 'no-cache' }
    # Resolve main once, then download every file from that immutable commit.
    # This avoids stale raw.githubusercontent.com CDN responses and mixed releases.
    $commit = (Invoke-RestMethod -Headers $headers -Uri 'https://api.github.com/repos/hi1245785/tune25/commits/main' -TimeoutSec 20).sha
    if (-not $commit) { throw 'GitHub did not return the latest commit SHA' }

    function Get-GitHubFileText([string]$path) {
        $uri = 'https://api.github.com/repos/hi1245785/tune25/contents/' + $path + '?ref=' + $commit
        $item = Invoke-RestMethod -Headers $headers -Uri $uri -TimeoutSec 30
        if (-not $item.content) { throw ('GitHub returned no file content for ' + $path) }
        $encoded = $item.content -replace '\s', ''
        return [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($encoded))
    }

    $releaseVersion = (Get-GitHubFileText 'VERSION').Trim()
    if ($releaseVersion -notmatch '^\d+\.\d+\.\d+$') { throw ('Invalid release version: ' + $releaseVersion) }

    $downloadedText = Get-GitHubFileText 'tune25.py'
    $versionMatch = [regex]::Match($downloadedText, '(?m)^\s*APP_VERSION\s*=\s*["'']([^"'']+)["'']')
    if (-not $versionMatch.Success) { throw 'Downloaded app source has no readable APP_VERSION declaration' }
    $downloadedVersion = $versionMatch.Groups[1].Value.Trim()
    if ($downloadedVersion -ne $releaseVersion) {
        throw ('GitHub commit ' + $commit + ' has VERSION ' + $releaseVersion + ' but app source ' + $downloadedVersion)
    }
    if ($downloadedText.Length -lt 20000) { throw 'Downloaded app file is unexpectedly small' }
    [IO.File]::WriteAllText($env:NEW, $downloadedText, [Text.UTF8Encoding]::new($false))

    $launcherText = Get-GitHubFileText 'run_tune25.bat'
    if ($launcherText.Length -lt 100) { throw 'Downloaded launcher is unexpectedly small' }
    [IO.File]::WriteAllText($env:NEW_LAUNCHER, $launcherText, [Text.Encoding]::Default)

    Copy-Item -Force $env:SCRIPT $env:BACKUP
    Copy-Item -Force $env:LAUNCHER $env:LAUNCHER_BACKUP
    Move-Item -Force $env:NEW $env:SCRIPT
    Move-Item -Force $env:NEW_LAUNCHER $env:LAUNCHER
    Start-Process $env:LAUNCHER -WorkingDirectory $env:APP_DIR
    exit 0
}
catch {
    Write-Host ('tune25 update failed: ' + $_.Exception.Message)
    exit 1
}
"""
        ps_text = ps_text.replace('\\\\', '\\')
        try:
            with open(ps_script, "w", encoding="utf-8") as file:
                file.write(ps_text)
            with open(helper, "w", encoding="utf-8") as file:
                file.write(helper_text)
            flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            subprocess.Popen(["cmd.exe", "/c", helper], creationflags=flags, close_fds=True)
            self.status("Installing update… tune25 will reopen automatically.", 10000)
            self._close()
        except Exception as exc:
            self.mb.showerror("Update failed", str(exc), parent=self.root)

    def _load_appearance_settings(self):
        global BG, PANEL, SIDE, BAR, FIELD, SEL, HOVER, NAV_SEL, FG, MUTED, ACCENT
        cfg = self.core.settings
        # Theme palettes. Omega is deliberately true black with a monochrome finish.
        theme = str(cfg.get("theme", "midnight")).strip().lower()
        palettes = {
            "midnight": ("#101426", "#171D32", "#11172A", "#0D1222", "#202B45", "#2B3C59", "#24364D", "#1D3D4B", "#F4F7FC", "#A5B1C7", None),
            "omega": ("#000000", "#080808", "#030303", "#000000", "#111111", "#242424", "#171717", "#1B1B1B", "#FFFFFF", "#929292", "#FFFFFF"),
            "arctic": ("#07121B", "#102331", "#091A27", "#07131E", "#19384A", "#28566B", "#20485B", "#1D4054", "#F0FAFF", "#9CBAC8", "#67D9FF"),
            "rose": ("#160812", "#28101F", "#1C0B17", "#14070F", "#3B1A30", "#63304F", "#48223A", "#512541", "#FFF3FA", "#C9A7B9", "#FF75B7"),
            "emerald": ("#06130F", "#0D211A", "#091912", "#06120D", "#173A2B", "#285A43", "#1F4936", "#1C422F", "#F1FFF7", "#9ABDAA", "#54E6A5"),
        }
        self._theme_name = theme if theme in palettes else "midnight"
        BG, PANEL, SIDE, BAR, FIELD, SEL, HOVER, NAV_SEL, FG, MUTED, theme_accent = palettes[self._theme_name]
        if theme_accent is None:
            saved_accent = str(cfg.get("accent", "#20C997")).strip()
            if saved_accent.lower() in ("#72f2dc", "#72f2dcff", "#ff54c8", "#65f4ff", "#9b7bff"):
                saved_accent = "#20C997"
                cfg["accent"] = saved_accent
            ACCENT = saved_accent or "#9B7BFF"
        else:
            ACCENT = theme_accent
        self._font_family = cfg.get("font", "Segoe UI" if sys.platform == "win32" else "TkDefaultFont")
        self._font_size = int(_clamp(cfg.get("font_size", 10), 8, 20, 10))

    def _wallpaper_native_png(self, path):
        """Convert formats Tk cannot read (notably JPEG) using Windows' built-in imaging."""
        if sys.platform != "win32":
            return None
        try:
            folder = os.path.join(os.path.dirname(DATA_FILE), "wallpapers")
            os.makedirs(folder, exist_ok=True)
            target = os.path.join(
                folder, "tk-" + hashlib.sha256(os.path.abspath(path).encode("utf-8")).hexdigest()[:18] + ".png")
            if not os.path.isfile(target) or os.path.getmtime(target) < os.path.getmtime(path):
                source_ps = os.path.abspath(path).replace("'", "''")
                target_ps = target.replace("'", "''")
                script = (
                    "Add-Type -AssemblyName System.Drawing; "
                    "$im=[System.Drawing.Image]::FromFile('" + source_ps + "'); "
                    "try {$im.Save('" + target_ps + "', [System.Drawing.Imaging.ImageFormat]::Png)} "
                    "finally {$im.Dispose()}"
                )
                subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive",
                     "-ExecutionPolicy", "Bypass", "-Command", script],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=25
                )
            return target if os.path.isfile(target) and os.path.getsize(target) else None
        except Exception:
            return None

    def _apply_wallpaper_image(self):
        """Load the selected image and paint every wallpaper surface."""
        canvases = [
            getattr(self, "wallpaper_background", None),
            getattr(self, "wallpaper_banner", None),
        ]
        canvases = [canvas for canvas in canvases if canvas is not None]
        path = self.core.settings.get("custom_wallpaper", "")
        # Avoid -transparentcolor: it punches holes through the top-level window
        # to the desktop instead of revealing the wallpaper canvas behind widgets.
        self._wallpaper_error = ""
        self._wallpaper_source = None
        self._wallpaper_backend = None
        self._wallpaper_photo = None
        self._wallpaper_photos = {}
        if not canvases:
            self._wallpaper_error = "Wallpaper surfaces are not ready."
            return False
        for canvas in canvases:
            canvas.delete("all")
            canvas.configure(bg=BG)
        if not path:
            return True
        if not os.path.isfile(path):
            self._wallpaper_error = "The saved wallpaper file can't be found."
            return False
        try:
            try:
                from PIL import Image
                self._wallpaper_source = Image.open(path).convert("RGB")
                self._wallpaper_backend = "pillow"
            except ImportError:
                native_path = path
                try:
                    self._wallpaper_source = self.tk.PhotoImage(file=native_path)
                except Exception:
                    native_path = self._wallpaper_native_png(path)
                    if not native_path:
                        raise RuntimeError(
                            "This image needs Pillow or Windows image conversion. "
                            "Run the tune25 launcher so Pillow can be installed."
                        )
                    self._wallpaper_source = self.tk.PhotoImage(file=native_path)
                self._wallpaper_backend = "tk"
            self._render_wallpaper_image()
            return True
        except Exception as exc:
            self._wallpaper_source = None
            self._wallpaper_photo = None
            self._wallpaper_photos = {}
            self._wallpaper_error = "Wallpaper could not be opened: %s" % shorten(exc, 115)
            for canvas in canvases:
                canvas.delete("all")
                canvas.configure(bg=BG)
            return False

    def _render_wallpaper_image(self):
        """Render the same cover-scaled wallpaper into both background canvases."""
        if self._wallpaper_source is None:
            return
        canvases = [
            getattr(self, "wallpaper_background", None),
            getattr(self, "wallpaper_banner", None),
        ]
        photos = {}
        try:
            for canvas in canvases:
                if canvas is None or not canvas.winfo_exists():
                    continue
                width = max(1, canvas.winfo_width())
                height = max(1, canvas.winfo_height())
                if self._wallpaper_backend == "pillow":
                    from PIL import Image, ImageTk, ImageOps
                    resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
                    image = ImageOps.fit(self._wallpaper_source, (width, height), method=resampling)
                    photo = ImageTk.PhotoImage(image)
                else:
                    photo = self._wallpaper_source
                    sw, sh = photo.width(), photo.height()
                    if sw >= width and sh >= height:
                        divisor = max(1, int(min(sw / width, sh / height)))
                        if divisor > 1:
                            photo = photo.subsample(divisor, divisor)
                    else:
                        grow = max(1, int(max(width / max(1, sw), height / max(1, sh)) + 0.999))
                        if grow > 1:
                            photo = photo.zoom(grow, grow)
                canvas.delete("all")
                canvas.create_image(width // 2, height // 2, image=photo, anchor="center")
                photos[str(canvas)] = photo
            self._wallpaper_photos = photos
            self._wallpaper_photo = next(iter(photos.values()), None)
        except Exception as exc:
            self._wallpaper_error = "Wallpaper preview failed: %s" % shorten(exc, 100)

    def _schedule_wallpaper_resize(self, event=None):
        allowed = (self.root, getattr(self, "wallpaper_background", None), getattr(self, "wallpaper_banner", None))
        if event is not None and event.widget not in allowed:
            return
        if self._wallpaper_source is None:
            return
        try:
            if self._wallpaper_resize_job:
                self.root.after_cancel(self._wallpaper_resize_job)
            self._wallpaper_resize_job = self.root.after(280, self._render_wallpaper_image)
        except Exception:
            pass

    def _apply_appearance_live(self):
        """Apply saved appearance to the running player without restarting."""
        old = getattr(self, "_previous_palette", {})
        self._load_appearance_settings()
        palette_keys = ("BG", "PANEL", "SIDE", "BAR", "FIELD", "SEL", "HOVER", "NAV_SEL", "FG", "MUTED", "ACCENT")
        new = {key: globals()[key] for key in palette_keys}
        replacements = {old[k]: new[k] for k in palette_keys if k in old and old[k] != new[k]}
        replacements.update({
            "#17232e": new["FIELD"], "#263541": new["FIELD"],
            "#d9dfe5": new["FG"], "#ff405d": "#ff405d",
        })
        def recolor(widget):
            try:
                options = widget.configure()
            except Exception:
                options = {}
            for option in ("bg", "background", "fg", "foreground", "insertbackground",
                           "selectbackground", "selectforeground", "activebackground",
                           "activeforeground", "highlightbackground", "troughcolor"):
                try:
                    if option in options:
                        current = widget.cget(option)
                        if current in replacements:
                            widget.configure(**{option: replacements[current]})
                except Exception:
                    continue
            try:
                for child in widget.winfo_children():
                    recolor(child)
            except Exception:
                pass
        recolor(self.root)
        try:
            self.f_norm.configure(family=self._font_family, size=self._font_size, weight="normal")
            self.f_bold.configure(family=self._font_family, size=self._font_size, weight="bold")
            self.f_title.configure(family=self._font_family, size=self._font_size + 11, weight="bold")
            self.f_big.configure(family=self._font_family, size=self._font_size + 20, weight="bold")
            self.f_small.configure(family=self._font_family, size=max(8, self._font_size - 1))
            style = self.ttk.Style(self.root)
            style.configure("Treeview", background=PANEL, fieldbackground=PANEL,
                            foreground=FG, font=self.f_norm)
            style.configure("Treeview.Heading", background=FIELD, foreground=MUTED,
                            font=self.f_bold)
            style.configure("Vertical.TScrollbar", background=FIELD,
                            troughcolor=PANEL, arrowcolor=MUTED)
            self.tree.tag_configure("hover", background=HOVER)
            self.tree.tag_configure("playing", foreground=ACCENT)
            self.tree.tag_configure("heart_hover", foreground=FG)
            self.tree.tag_configure("heart_liked", foreground="#FF6B9D")
        except Exception:
            pass
        wallpaper_ok = False
        try:
            self.root.configure(bg=BG)
            wallpaper_ok = self._apply_wallpaper_image()
        except Exception:
            wallpaper_ok = False
        self._previous_palette = new
        try:
            self.root.update_idletasks()
        except Exception:
            pass
        return wallpaper_ok

    def open_settings(self):
        tk = self.tk
        from tkinter import colorchooser, filedialog
        cfg = self.core.settings

        win = tk.Toplevel(self.root)
        win.title("tune25  /  Control Center")
        win.configure(bg=BG)
        win.geometry("1020x760")
        win.minsize(820, 640)
        win.transient(self.root)
        win.grab_set()

        rail = tk.Frame(win, bg=SIDE, width=215)
        rail.pack(side="left", fill="y")
        rail.pack_propagate(False)
        tk.Label(rail, text="✦  tune25", bg=SIDE, fg=FG,
                 font=("Segoe UI", 25, "bold")).pack(anchor="w", padx=22, pady=(27, 1))
        tk.Label(rail, text="THE LISTENING STUDIO", bg=SIDE, fg=ACCENT,
                 font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=25, pady=(0, 30))
        tk.Frame(rail, bg=FIELD, height=1).pack(fill="x", padx=18, pady=(0, 20))
        tk.Label(rail, text="PERSONALIZATION", bg=SIDE, fg=MUTED,
                 font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=22, pady=(0, 10))
        tk.Label(rail, text="✦    Appearance", bg=NAV_SEL, fg=FG,
                 font=("Segoe UI", 10, "bold"), padx=14, pady=13,
                 anchor="w").pack(fill="x", padx=12)
        tk.Label(rail, text="Shape your listening space.\nYour music, library and playlists stay untouched.",
                 bg=SIDE, fg=MUTED, font=("Segoe UI", 9),
                 justify="left", wraplength=172).pack(side="bottom", anchor="w", padx=22, pady=24)

        main = tk.Frame(win, bg=BG)
        main.pack(side="left", fill="both", expand=True)
        header = tk.Frame(main, bg=BG)
        header.pack(fill="x", padx=30, pady=(25, 18))
        titlebox = tk.Frame(header, bg=BG)
        titlebox.pack(side="left", fill="x", expand=True)
        tk.Label(titlebox, text="Make it yours.", bg=BG, fg=FG,
                 font=("Segoe UI", 36, "bold")).pack(anchor="w")
        tk.Label(titlebox, text="A louder, brighter home for your music.",
                 bg=BG, fg=MUTED, font=("Segoe UI", 12)).pack(anchor="w", pady=(5, 0))
        close = tk.Label(header, text="✕", bg=PANEL, fg=MUTED,
                         font=("Segoe UI", 12, "bold"), padx=13, pady=9, cursor="hand2")
        close.pack(side="right", anchor="n")
        close.bind("<Button-1>", lambda e: win.destroy())
        close.bind("<Enter>", lambda e: close.configure(bg=SEL, fg=FG))
        close.bind("<Leave>", lambda e: close.configure(bg=PANEL, fg=MUTED))
        tk.Frame(main, bg=FIELD, height=1).pack(fill="x", padx=30)

        viewport = tk.Frame(main, bg=BG)
        viewport.pack(fill="both", expand=True, padx=(30, 22), pady=(18, 8))
        canvas = tk.Canvas(viewport, bg=BG, highlightthickness=0, bd=0)
        scroll = self.ttk.Scrollbar(viewport, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        content = tk.Frame(canvas, bg=BG)
        content_id = canvas.create_window((0, 0), window=content, anchor="nw")
        content.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(content_id, width=e.width))
        def wheel(event):
            canvas.yview_scroll(int(-event.delta / 120), "units")
        canvas.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", wheel))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))

        custom_wallpaper_v = tk.StringVar(value=cfg.get("custom_wallpaper", ""))
        font_v = tk.StringVar(value=cfg.get("font", self._font_family))
        size_v = tk.IntVar(value=int(cfg.get("font_size", self._font_size)))
        theme_v = tk.StringVar(value=getattr(self, "_theme_name", "midnight"))
        accent_v = tk.StringVar(value=cfg.get("accent", ACCENT))

        def section(text):
            tk.Label(content, text=text, bg=BG, fg=ACCENT,
                     font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(12, 12))
        def card(title, desc):
            box = tk.Frame(content, bg=PANEL, padx=22, pady=19,
                           highlightthickness=1, highlightbackground=SEL)
            box.pack(fill="x", pady=(0, 16))
            tk.Label(box, text=title, bg=PANEL, fg=FG,
                     font=("Segoe UI", 15, "bold")).pack(anchor="w")
            tk.Label(box, text=desc, bg=PANEL, fg=MUTED,
                     font=("Segoe UI", 10), wraplength=650,
                     justify="left").pack(anchor="w", pady=(4, 14))
            return box

        section("01   /   THEMES")
        theme_box = card("Pick your entire tune25 look",
                         "Choose a theme below. Your choice is applied across the player, library, menus and settings when you save.")
        theme_grid = tk.Frame(theme_box, bg=PANEL)
        theme_grid.pack(fill="x")
        theme_names = [
            ("midnight", "MIDNIGHT", "#101426", "#20C997", "#171D32"),
            ("omega", "OMEGA", "#000000", "#FFFFFF", "#080808"),
            ("arctic", "ARCTIC", "#07121B", "#67D9FF", "#102331"),
            ("rose", "ROSE", "#160812", "#FF75B7", "#28101F"),
            ("emerald", "EMERALD", "#06130F", "#54E6A5", "#0D211A"),
        ]
        theme_tiles = {}
        theme_palette = {key: (base, accent, surface) for key, _label, base, accent, surface in theme_names}
        def paint_theme_tiles():
            for key, tile in theme_tiles.items():
                base, accent, surface = theme_palette[key]
                chosen = theme_v.get() == key
                tile.configure(
                    bg=base if chosen else surface,
                    fg=accent,
                    activebackground=base,
                    activeforeground=accent,
                    highlightbackground=accent if chosen else base,
                    highlightthickness=3 if chosen else 1,
                    text=("✓  " if chosen else "     ") + next(x[1] for x in theme_names if x[0] == key)
                )
        def choose_theme(key):
            theme_v.set(key)
            paint_theme_tiles()
            selected_theme_label.configure(text="Selected: " + key.upper())
        for index, (key, label, base, accent, surface) in enumerate(theme_names):
            tile = tk.Button(theme_grid, text=label, command=lambda k=key: choose_theme(k),
                             bg=surface, fg=accent,
                             activebackground=base, activeforeground=accent,
                             relief="flat", bd=0, cursor="hand2",
                             font=("Segoe UI", 10, "bold"), padx=14, pady=17,
                             highlightthickness=1, highlightbackground=base)
            tile.grid(row=index // 3, column=index % 3, sticky="ew",
                      padx=(0, 9), pady=(0, 9))
            theme_tiles[key] = tile
        for column in range(3):
            theme_grid.grid_columnconfigure(column, weight=1)
        selected_theme_label = tk.Label(theme_box, text="",
                                        bg=PANEL, fg=ACCENT,
                                        font=("Segoe UI", 9, "bold"))
        selected_theme_label.pack(anchor="w", pady=(5, 0))
        paint_theme_tiles()
        selected_theme_label.configure(text="Selected: " + theme_v.get().upper())

        section("02   /   ACCENT")
        card("One interface. Your accent.",
             "Choose a signature accent for Midnight. Omega stays pure black and white for a fully monochrome look.")

        section("03   /   ENVIRONMENT")
        wallpaper_box = card("Your own wallpaper",
                             "Your image fills the app background without a dim layer, colour tint, theme overlay, or decorative text.")
        tk.Label(wallpaper_box, text="Choose one image for the full-window background.",
                 bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w", pady=(0, 10))
        custom_row = tk.Frame(wallpaper_box, bg=PANEL)
        custom_row.pack(fill="x", pady=(12, 0))
        custom_name = tk.Label(custom_row,
                               text=(os.path.basename(custom_wallpaper_v.get())
                                     if custom_wallpaper_v.get() else "No custom image selected"),
                               bg=PANEL, fg=MUTED, font=("Segoe UI", 10, "bold"),
                               anchor="w")
        custom_name.pack(side="left", fill="x", expand=True)
        def choose_wallpaper():
            path = filedialog.askopenfilename(
                parent=win, title="Choose a tune25 wallpaper",
                filetypes=[("Wallpaper images", "*.png *.gif *.jpg *.jpeg *.bmp"),
                           ("PNG images", "*.png"), ("GIF images", "*.gif"),
                           ("All files", "*.*")]
            )
            if path:
                custom_wallpaper_v.set(path)
                custom_name.configure(text=os.path.basename(path), fg=ACCENT)
        def clear_wallpaper():
            custom_wallpaper_v.set("")
            custom_name.configure(text="No custom image selected", fg=MUTED)
        tk.Button(custom_row, text="＋  Choose image", command=choose_wallpaper,
                  bg=FIELD, fg=FG, activebackground=SEL, activeforeground=FG,
                  relief="flat", bd=0, cursor="hand2",
                  font=("Segoe UI", 9, "bold"), padx=12, pady=9).pack(side="right", padx=(6, 0))
        tk.Label(wallpaper_box, text="Wallpaper changes the background only. Accent colour stays yours.",
                 bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w", pady=(9, 0))
        tk.Button(custom_row, text="Remove", command=clear_wallpaper,
                  bg=FIELD, fg=MUTED, activebackground=SEL, activeforeground=FG,
                  relief="flat", bd=0, cursor="hand2",
                  font=("Segoe UI", 9), padx=10, pady=9).pack(side="right")

        section("04   /   INTERFACE")
        type_box = card("Typography & scale",
                        "Choose a typeface and adjust the interface size for comfortable listening.")
        type_row = tk.Frame(type_box, bg=PANEL)
        type_row.pack(fill="x", pady=(0, 10))
        tk.Label(type_row, text="Typeface", bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 9)).pack(side="left")
        self.ttk.Combobox(type_row, textvariable=font_v,
                          values=["Segoe UI", "Arial", "Calibri", "Verdana",
                                  "Tahoma", "Trebuchet MS", "Consolas"],
                          state="readonly", width=22).pack(side="right")
        size_row = tk.Frame(type_box, bg=PANEL)
        size_row.pack(fill="x")
        tk.Label(size_row, text="Interface size", bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 9)).pack(side="left")
        size_label = tk.Label(size_row, text=f"{size_v.get()} px", bg=PANEL,
                              fg=ACCENT, font=("Segoe UI", 9, "bold"))
        size_label.pack(side="right")
        tk.Scale(type_box, from_=8, to=20, resolution=1, orient="horizontal",
                 variable=size_v, showvalue=False, bg=PANEL, fg=FG,
                 troughcolor=FIELD, activebackground=ACCENT,
                 highlightthickness=0, bd=0,
                 command=lambda v: size_label.configure(text=f"{int(float(v))} px")
                 ).pack(fill="x", pady=(4, 0))

        section("05   /   SIGNATURE COLOR")
        accent_box = card("Your signature accent",
                           "Give active controls and highlights a color that feels unmistakably yours.")
        accent_row = tk.Frame(accent_box, bg=PANEL)
        accent_row.pack(fill="x")
        swatch = tk.Label(accent_row, text="  ●  ACCENT PREVIEW  ",
                          bg=accent_v.get(), fg="#090611",
                          font=("Segoe UI", 9, "bold"), padx=12, pady=11)
        swatch.pack(side="left")
        def choose_accent():
            chosen = colorchooser.askcolor(color=accent_v.get(), parent=win,
                                            title="Choose your tune25 accent")[1]
            if chosen:
                accent_v.set(chosen)
                swatch.configure(bg=chosen)
                accent_preview.configure(fg=chosen)
        tk.Button(accent_row, text="Choose custom color  ↗", command=choose_accent,
                  bg=FIELD, fg=FG, activebackground=SEL, activeforeground=FG,
                  relief="flat", bd=0, cursor="hand2",
                  font=("Segoe UI", 9, "bold"), padx=14, pady=10).pack(side="right")

        section("06   /   PREVIEW")
        preview = card("A glimpse of your player", "Preview of your chosen accent and interface styling.")
        preview_surface = tk.Frame(preview, bg=FIELD, padx=15, pady=13)
        preview_surface.pack(fill="x")
        accent_preview = tk.Label(preview_surface, text="◈  NOW PLAYING",
                                  bg=FIELD, fg=accent_v.get(),
                                  font=("Segoe UI", 8, "bold"))
        accent_preview.pack(anchor="w")
        tk.Label(preview_surface, text="Midnight City", bg=FIELD, fg=FG,
                 font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(5, 0))
        tk.Label(preview_surface, text="M83   •   Hurry Up, We're Dreaming",
                 bg=FIELD, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w")

        footer = tk.Frame(main, bg=BAR, padx=22, pady=13)
        footer.pack(fill="x", side="bottom")
        tk.Label(footer, text="Your songs and playlists are safe.",
                 bg=BAR, fg=MUTED, font=("Segoe UI", 8)).pack(side="left")
        def save_settings():
            chosen_wallpaper = custom_wallpaper_v.get().strip()
            if chosen_wallpaper and os.path.isfile(chosen_wallpaper):
                wallpaper_dir = os.path.join(os.path.dirname(DATA_FILE), "wallpapers")
                try:
                    os.makedirs(wallpaper_dir, exist_ok=True)
                    source_abs = os.path.abspath(chosen_wallpaper)
                    target_dir = os.path.abspath(wallpaper_dir)
                    if os.path.commonpath((source_abs, target_dir)) != target_dir:
                        ext = os.path.splitext(source_abs)[1].lower()
                        safe_name = hashlib.sha256(source_abs.encode("utf-8")).hexdigest()[:16] + ext
                        target = os.path.join(wallpaper_dir, safe_name)
                        if not os.path.isfile(target):
                            shutil.copy2(source_abs, target)
                        chosen_wallpaper = target
                except Exception as exc:
                    self.mb.showerror("Wallpaper could not be saved",
                                      "tune25 couldn't keep a copy of that image.\n" + str(exc),
                                      parent=win)
                    return
            cfg.update({"custom_wallpaper": chosen_wallpaper,
                        "font": font_v.get(), "font_size": int(size_v.get()),
                        "theme": theme_v.get(),
                        "accent": accent_v.get()})
            self.core.settings = cfg
            saved = self.core.save()
            wallpaper_ok = self._apply_appearance_live()
            win.destroy()
            if not saved:
                self.status("Appearance changed, but settings could not be saved to disk.", 7000)
            elif not wallpaper_ok and self._wallpaper_error:
                self.status(self._wallpaper_error, 9000)
            else:
                self.status("Saved instantly — new look and wallpaper applied.", 6500)
        save = tk.Button(footer, text="SAVE INSTANTLY  ✦", command=save_settings,
                         bg=ACCENT, fg="#090611", activebackground=ACCENT,
                         activeforeground="#090611", relief="flat", bd=0,
                         cursor="hand2", font=("Segoe UI", 9, "bold"),
                         padx=19, pady=11)
        save.pack(side="right")
        save.bind("<Enter>", lambda e: save.configure(bg=FG))
        save.bind("<Leave>", lambda e: save.configure(bg=ACCENT))

    # ---- building the window ---------------------------------------------
    def _px(self, n):
        return int(n * getattr(self, "sc", 1.0))

    def _button(self, parent, text, command, bg, width=None, anchor="center"):
        tk = self.tk
        b = tk.Label(parent, text=text, bg=bg, fg=FG, font=self.f_bold,
                     padx=16, pady=11, cursor="hand2", anchor=anchor,
                     highlightthickness=1, highlightbackground="#29395C",
                     highlightcolor=ACCENT, relief="flat", bd=0)
        if width:
            b.configure(width=width)

        def base_background():
            try:
                return parent.cget("bg")
            except Exception:
                return bg

        b.bind("<Button-1>", lambda e: (b.configure(bg=SEL), command()))
        b.bind("<ButtonRelease-1>", lambda e: b.configure(bg=HOVER))
        b.bind("<Enter>", lambda e: b.configure(bg=HOVER, fg=ACCENT,
                                                 highlightbackground=ACCENT))
        b.bind("<Leave>", lambda e: b.configure(bg=base_background(), fg=FG,
                                                 highlightbackground=SEL))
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
        root.geometry("%dx%d" % (px(1500), px(920)))
        root.minsize(px(1000), px(640))
        root.configure(bg=BG)

        fam = self._font_family
        fs = self._font_size
        self.f_norm = tkfont.Font(family=fam, size=fs)
        self.f_bold = tkfont.Font(family=fam, size=fs, weight="bold")
        self.f_title = tkfont.Font(family=fam, size=fs + 11, weight="bold")
        self.f_big = tkfont.Font(family=fam, size=fs + 20, weight="bold")
        self.f_small = tkfont.Font(family=fam, size=max(8, fs - 1))

        root.grid_rowconfigure(0, weight=1)
        root.grid_columnconfigure(1, weight=1)
        root.grid_columnconfigure(2, weight=0)
        root.grid_columnconfigure(3, weight=0)

        # Full-window wallpaper image, behind the player interface.
        self.wallpaper_background = tk.Canvas(root, bg=BG, highlightthickness=0, bd=0)
        self.wallpaper_background.place(x=0, y=0, relwidth=1, relheight=1)
        self.wallpaper_background.tk.call("lower", self.wallpaper_background._w)
        self.wallpaper_background.bind("<Configure>", self._schedule_wallpaper_resize, add="+")
        root.bind("<Configure>", self._schedule_wallpaper_resize, add="+")
        # sidebar
        side = tk.Frame(root, bg=SIDE, width=px(244))
        self.sidebar_frame = side
        side.grid(row=0, column=0, sticky="ns")
        side.pack_propagate(False)
        side.configure(highlightthickness=1, highlightbackground="#20344F")
        brand = tk.Frame(side, bg=SIDE)
        brand.pack(fill="x", padx=18, pady=(25, 25))
        tk.Label(brand, text="◈", bg=SIDE, fg=ACCENT,
                 font=(fam, fs + 17, "bold")).pack(side="left", padx=(0, 10))
        brand_text = tk.Frame(brand, bg=SIDE)
        brand_text.pack(side="left")
        tk.Label(brand_text, text="tune25", bg=SIDE, fg=FG,
                 font=(fam, fs + 18, "bold")).pack(anchor="w")
        tk.Label(brand_text, text="SOUND / IN MOTION", bg=SIDE, fg=ACCENT,
                 font=(fam, max(7, fs - 2), "bold")).pack(anchor="w", pady=(1, 0))
        self._button(side, "+  Add folder", self.add_folder, SIDE, anchor="w"
                     ).pack(fill="x", padx=10, pady=3)
        self._button(side, "+  Add files", self.add_files, SIDE, anchor="w"
                     ).pack(fill="x", padx=10, pady=3)
        self._button(side, "+  Add from link", self.add_link, SIDE, anchor="w"
                     ).pack(fill="x", padx=10, pady=3)
        self._button(side, "♫  Free licensed music", self.open_free_music, SIDE, anchor="w"
                     ).pack(fill="x", padx=10, pady=3)
        tk.Frame(side, bg=FIELD, height=1).pack(fill="x", padx=16, pady=(14, 0))
        tk.Label(side, text="YOUR MUSIC", bg=SIDE, fg=MUTED, font=self.f_small
                 ).pack(anchor="w", padx=20, pady=(18, 8))
        self._button(side, "Delete playlist", self.delete_playlist, SIDE, anchor="w"
                     ).pack(side="bottom", fill="x", padx=8, pady=(0, 8))
        self._button(side, "New playlist", self.new_playlist, SIDE, anchor="w"
                     ).pack(side="bottom", fill="x", padx=8, pady=1)
        self._button(side, "↻  Check for updates", self.check_for_updates, SIDE, anchor="w"
                     ).pack(side="bottom", fill="x", padx=8, pady=1)
        self._button(side, "⚙  Settings", self.open_settings, SIDE, anchor="w"
                     ).pack(side="bottom", fill="x", padx=8, pady=(1, 10))
        self.nav = tk.Listbox(side, bg=SIDE, fg=FG, selectbackground=NAV_SEL,
                              selectforeground=ACCENT, activestyle="none",
                              highlightthickness=0, borderwidth=0,
                              exportselection=False, font=self.f_bold, height=12)
        self.nav.pack(fill="both", expand=True, padx=12, pady=(4, 12))
        self.nav.bind("<<ListboxSelect>>", self._on_nav)
        self.nav.bind("<space>", self._key_space)

        # main area
        main = tk.Frame(root, bg=BG)
        self.main_frame = main
        main.grid(row=0, column=1, sticky="nsew")
        main.grid_rowconfigure(1, weight=1)
        main.grid_columnconfigure(0, weight=1)

        head = tk.Frame(main, bg=BG, height=142)
        head.grid(row=0, column=0, columnspan=2, sticky="ew", padx=20, pady=(14, 12))
        head.grid_propagate(False)
        self.wallpaper_banner = tk.Canvas(head, bg=BG, highlightthickness=0, bd=0)
        self.wallpaper_banner.place(x=0, y=0, relwidth=1, relheight=1)
        self.wallpaper_banner.tk.call("lower", self.wallpaper_banner._w)
        self.wallpaper_banner.bind("<Configure>", self._schedule_wallpaper_resize, add="+")
        titles = tk.Frame(head, bg=BG)
        titles.pack(side="left")
        self.title_var = tk.StringVar()
        self.sub_var = tk.StringVar()
        tk.Label(titles, textvariable=self.title_var, bg=BG, fg=FG,
                 font=(fam, fs + 25, "bold"), anchor="w").pack(anchor="w")
        tk.Label(titles, textvariable=self.sub_var, bg=BG, fg=MUTED,
                 font=(fam, fs, "normal"), anchor="w").pack(anchor="w", pady=(7, 0))
        self.search_var = tk.StringVar()
        self.search = tk.Entry(head, textvariable=self.search_var, bg=FIELD, fg=FG,
                               insertbackground=FG, relief="flat",
                               font=self.f_norm, width=30)
        self.search.pack(side="right", ipady=9, ipadx=8)
        tk.Label(head, text="FIND A TRACK", bg=BG, fg=ACCENT, font=self.f_small
                 ).pack(side="right", padx=10)
        self.search_var.trace_add("write", self._on_search)

        # Library actions sit above the song-list panel, beside the heading.
        actions = tk.Frame(head, bg=BG)
        actions.pack(side="bottom", anchor="w", fill="x", pady=(10, 0))
        self._button(actions, "↶  UNDO", self.undo_deletion, BG,
                     anchor="center").pack(side="left", padx=(0, 8))
        self._button(actions, "DELETE ALL", self.delete_all_songs, BG,
                     anchor="center").pack(side="left")
        self._button(actions, "CLEAN DUPLICATES", self.delete_duplicate_songs, BG,
                     anchor="center").pack(side="right")

        st = ttk.Style(root)
        st.theme_use("clam")
        st.configure("Treeview", background=PANEL, fieldbackground=PANEL,
                     foreground=FG, borderwidth=0, rowheight=px(72), font=self.f_norm, relief="flat",
                     padding=(10, 9))
        st.map("Treeview", background=[("selected", SEL)],
               foreground=[("selected", FG)])
        st.configure("Treeview.Heading", background=FIELD, foreground=ACCENT,
                     relief="flat", borderwidth=0, font=self.f_bold, padding=(14, 14))
        st.map("Treeview.Heading", background=[("active", BG)])
        st.configure("Vertical.TScrollbar", background=FIELD, troughcolor=PANEL,
                     borderwidth=0, arrowcolor=MUTED)

        self.tree = ttk.Treeview(main, columns=("n", "title", "artist", "time", "heart"),
                                 show="tree headings", selectmode="extended")
        self.tree.heading("#0", text="ART / RANK", anchor="w")
        self.tree.column("#0", width=px(82), minwidth=px(82), stretch=False, anchor="center")
        for col, text, width, anchor, stretch in (
            ("n", "#", 44, "e", False),
            ("title", "Title", 340, "w", True),
            ("artist", "Artist", 200, "w", True),
            ("time", "Time", 70, "e", False),
            ("heart", "", 34, "center", False),
        ):
            self.tree.heading(col, text=text, anchor=anchor)
            self.tree.column(col, width=px(width), anchor=anchor, stretch=stretch)
        self.tree.tag_configure("hover", background=HOVER)
        self.tree.tag_configure("playing", foreground=ACCENT, background="#17233D")
        self.tree.tag_configure("heart_hover", foreground="#EED7F4")
        self.tree.tag_configure("heart_liked", foreground="#FF6B9D")
        sb = ttk.Scrollbar(main, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=1, column=0, sticky="nsew", padx=(22, 0), pady=(0, 14))
        sb.grid(row=1, column=1, sticky="ns", pady=(0, 14), padx=(0, 12))
        self.tree.bind("<Motion>", self._on_hover)
        self.tree.bind("<Button-1>", self._on_tree_click, add="+")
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
        tk.Label(main, textvariable=self.status_var, bg=BG, fg=MUTED,
                 font=self.f_small, anchor="w").grid(
            row=2, column=0, columnspan=2, sticky="ew", padx=16, pady=6)

        # Built-in lyrics panel: hidden until the microphone icon is clicked.
        self._lyrics_panel_width = px(340)
        self.lyrics_sash = tk.Frame(root, bg=FIELD, width=px(6), cursor="sb_h_double_arrow")
        self.lyrics_sash.grid_propagate(False)
        self.lyrics_sash.bind("<Button-1>", self._start_lyrics_resize)
        self.lyrics_sash.bind("<B1-Motion>", self._drag_lyrics_resize)
        self.lyrics_sash.bind("<Enter>", lambda e: self.lyrics_sash.configure(bg=ACCENT))
        self.lyrics_sash.bind("<Leave>", lambda e: self.lyrics_sash.configure(bg=FIELD))
        self.lyrics_panel = tk.Frame(root, bg=BG, width=self._lyrics_panel_width,
                                     highlightthickness=1, highlightbackground="#263541")
        self.lyrics_panel.grid_propagate(False)
        self.lyrics_panel.grid_columnconfigure(0, weight=1)
        self.lyrics_panel.grid_rowconfigure(5, weight=1)
        lyric_head = tk.Frame(self.lyrics_panel, bg=BG)
        lyric_head.grid(row=0, column=0, sticky="ew", padx=16, pady=(16, 7))
        tk.Label(lyric_head, text="NOW PLAYING  /  LYRICS", bg=BG, fg=ACCENT,
                 font=self.f_bold).pack(side="left")
        self._lyrics_font_size = 13
        size_controls = tk.Frame(lyric_head, bg=BG)
        size_controls.pack(side="right", padx=(8, 10))
        for label, delta in (("A−", -1), ("A+", 1)):
            control = tk.Label(size_controls, text=label, bg=BG, fg=MUTED,
                               font=self.f_bold, cursor="hand2", padx=5)
            control.pack(side="left")
            control.bind("<Button-1>", lambda e, d=delta: self._change_lyrics_size(d))
            control.bind("<Enter>", lambda e, w=control: w.configure(fg=ACCENT))
            control.bind("<Leave>", lambda e, w=control: w.configure(fg=MUTED))
        self.lyrics_compact_button = tk.Label(
            lyric_head, text="MINI", bg=BG, fg=MUTED,
            font=self.f_bold, cursor="hand2", padx=7)
        self.lyrics_compact_button.pack(side="right")
        self.lyrics_compact_button.bind(
            "<Button-1>", lambda e: self.toggle_lyrics_compact())
        self.lyrics_compact_button.bind(
            "<Enter>", lambda e: self.lyrics_compact_button.configure(fg=ACCENT))
        self.lyrics_compact_button.bind(
            "<Leave>", lambda e: self.lyrics_compact_button.configure(fg=MUTED))
        close_lyrics = tk.Label(lyric_head, text="×", bg=BG, fg=MUTED,
                                font=self.f_title, cursor="hand2")
        close_lyrics.pack(side="right")
        close_lyrics.bind("<Button-1>", lambda e: self.close_lyrics())
        self.lyrics_cover = tk.Canvas(self.lyrics_panel, width=170, height=170,
                                      bg=PANEL, highlightthickness=1,
                                      highlightbackground=FIELD, bd=0)
        self.lyrics_cover.grid(row=1, column=0, padx=12, pady=(2, 8))
        self.lyrics_song = tk.Label(self.lyrics_panel, text="Choose a song",
                                    bg=BG, fg=FG, font=self.f_title,
                                    wraplength=264, justify="center", anchor="center")
        self.lyrics_song.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 1))
        self.lyrics_artist = tk.Label(self.lyrics_panel, text="",
                                      bg=BG, fg=MUTED, font=self.f_norm,
                                      wraplength=264, justify="center", anchor="center")
        self.lyrics_artist.grid(row=3, column=0, sticky="ew", padx=12, pady=(0, 8))
        next_card = tk.Frame(self.lyrics_panel, bg=PANEL, padx=12, pady=8,
                             highlightthickness=1, highlightbackground=FIELD)
        self.lyrics_next_card = next_card
        next_card.grid(row=4, column=0, sticky="ew", padx=12, pady=(0, 8))
        tk.Label(next_card, text="UP NEXT", bg=PANEL, fg=ACCENT,
                 font=self.f_small).pack(anchor="w")
        self.lyrics_next = tk.Label(next_card, text="No queued track",
                                    bg=PANEL, fg=FG, font=self.f_bold,
                                    wraplength=245, justify="left", anchor="w")
        self.lyrics_next.pack(anchor="w", fill="x", pady=(2, 0))
        self.lyrics_next_art = tk.Canvas(next_card, width=68, height=68, bg=FIELD,
                                         highlightthickness=0, bd=0)
        self.lyrics_next_art.pack(side="left", pady=(8, 0))
        self.lyrics_next_mic = tk.Label(next_card, text="🎤", bg=PANEL, fg=ACCENT,
                                        font=("Segoe UI Emoji", 9), cursor="hand2")
        self.lyrics_next_mic.pack(side="right", anchor="se", padx=(8, 0), pady=(8, 0))
        self.lyrics_next_mic.bind("<Button-1>", lambda e: self.open_lyrics(show_up_next=True))
        lyric_body = tk.Frame(self.lyrics_panel, bg=PANEL,
                              highlightthickness=1, highlightbackground="#263541")
        lyric_body.grid(row=5, column=0, sticky="nsew", padx=12, pady=(0, 12))
        self.lyrics_text = tk.Text(lyric_body, wrap="word", bg=PANEL, fg=FG,
                                   insertbackground=FG, relief="flat", borderwidth=0,
                                   padx=12, pady=18,
                                   font=(self.f_norm.actual("family"), self._lyrics_font_size, "bold"),
                                   spacing1=5, spacing3=8, state="disabled")
        lyric_scroll = ttk.Scrollbar(lyric_body, orient="vertical",
                                     command=self.lyrics_text.yview)
        self.lyrics_text.configure(yscrollcommand=lyric_scroll.set)
        lyric_scroll.pack(side="right", fill="y")
        self.lyrics_text.pack(side="left", fill="both", expand=True)
        self.lyrics_text.tag_configure("current", foreground="#FFFFFF", background="#164B49", font=(self.f_norm.actual("family"), self._lyrics_font_size, "bold"), spacing1=7, spacing3=9)
        self.lyrics_text.tag_configure("normal", foreground=FG, justify="center", spacing1=6, spacing3=8)
        self.lyrics_text.tag_configure("muted", foreground=MUTED, justify="center", spacing1=6, spacing3=8)
        self.lyrics_sash.grid_remove()
        self.lyrics_panel.grid_remove()
        self._lyrics_path = None
        self._lyrics_lines = []
        self._lyrics_job = None
        self._lyrics_last = -1
        self._lyrics_request = 0
        self._lyrics_compact = False
        self._lyrics_normal_geometry = None

        # bottom player bar
        bar = tk.Frame(root, bg=BAR, height=px(118), highlightthickness=1, highlightbackground="#263A50")
        self.player_bar = bar
        bar.grid(row=1, column=0, columnspan=3, sticky="ew")
        bar.grid_propagate(False)
        bar.grid_columnconfigure(1, weight=1)
        bar.grid_rowconfigure(0, weight=1)

        left = tk.Frame(bar, bg=BAR, width=px(350))
        left.grid(row=0, column=0, sticky="nsw", padx=16)
        left.pack_propagate(False)
        self.art_size = px(82)
        self.art = tk.Canvas(left, width=self.art_size, height=self.art_size, bg=BAR,
                             highlightthickness=0)
        self.art.pack(side="left")
        inner = tk.Frame(left, bg=BAR)
        inner.pack(side="left", padx=(12, 0))
        title_row = tk.Frame(inner, bg=BAR)
        title_row.pack(anchor="w")
        self.np_title = tk.Label(title_row, text="Nothing playing", bg=BAR, fg=FG,
                                 font=self.f_bold, anchor="w")
        self.np_title.pack(side="left")
        self.b_lyrics = tk.Label(title_row, text="🎤", bg=BAR, fg=MUTED,
                                 font=("Segoe UI Emoji", 8), cursor="hand2", padx=2)
        self.b_lyrics.pack(side="left")
        self.b_lyrics.bind("<Button-1>", lambda e: self.open_lyrics())
        self.b_lyrics.bind("<Enter>", lambda e: self.b_lyrics.configure(fg=ACCENT))
        self.b_lyrics.bind("<Leave>", lambda e: self.b_lyrics.configure(fg=MUTED))
        self.np_artist = tk.Label(inner, text="", bg=BAR, fg=MUTED,
                                  font=self.f_small, anchor="w")
        self.np_artist.pack(anchor="w")
        self._set_art("", None)
        self._refresh_queue_preview()

        mid = tk.Frame(bar, bg=BAR)
        mid.grid(row=0, column=1, sticky="ew", padx=10)
        row = tk.Frame(mid, bg=BAR)
        row.pack(pady=(12, 5))
        self.b_shuffle = self._button(row, "⇄  SHUFFLE", self.toggle_shuffle, BAR, width=11)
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

        right = tk.Frame(bar, bg=BAR, width=px(250))
        right.grid(row=0, column=2, sticky="nsew", padx=(8, 16))
        right.grid_columnconfigure(1, weight=1)
        right.pack_propagate(False)
        tk.Label(right, text="◖", bg=BAR, fg=ACCENT,
                 font=(fam, fs + 8, "bold")).pack(side="left", padx=(0, 8))
        self.vol = Bar(right, px(28), on_drag=self._vol_drag,
                       on_commit=self._vol_commit)
        self.vol.c.configure(width=px(150), height=px(28))
        self.vol.c.pack(side="left", fill="x", expand=True, padx=(0, 8), pady=(0, 0))
        self.vol_value = tk.Label(right, text="80%", bg=BAR, fg=FG, font=self.f_small, width=4)
        self.vol_value.pack(side="left")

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
        self.b_shuffle.configure(
            text="⇄  SHUFFLE ON" if self.core.shuffle else "⇄  SHUFFLE",
            fg=ACCENT if self.core.shuffle else FG)
        names = {"off": "Repeat", "all": "Repeat all", "one": "Repeat 1"}
        self.b_repeat.configure(text=names[self.core.repeat],
                                fg=FG if self.core.repeat == "off" else ACCENT)
        self.b_play.set_kind("pause" if (self.loaded and not self.paused) else "play")

    def _refresh_nav(self):
        if self.view is not None and (
                self.view not in self.core.playlists
                or (self.view == self.liked_playlist
                    and not self.core.playlists.get(self.liked_playlist))):
            self.view = None
        self.nav.delete(0, "end")
        self.nav.insert("end", "  Library")
        self.nav_names = [n for n, tracks in self.core.playlists.items()
                          if n != self.liked_playlist or bool(tracks)]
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
            liked = p in self.core.playlists.get(self.liked_playlist, [])
            heart = "♥" if liked else ("♡" if str(i) == self._hover else "")
            title_text = m["title"]
            streams = self._song_stream_count(m)
            # Clean album artwork; show the #1 marker beside the song title instead.
            rarity = self._song_rarity(streams)
            rarity_label = {"LEGENDARY": "LEGENDARY", "EPIC": "EPIC",
                            "RARE": "RARE", "COOL": "COOL",
                            "COMMON": "COMMON"}.get(rarity, "")
            # Use plain text rather than emoji: Windows Treeview fonts can omit
            # emoji glyphs, making the whole #1 marker appear to be missing.
            badge = ("   [#1  " + rarity_label + "]") if streams is not None else ""
            cover = self._cover_photo(p, self._px(54))
            if cover is None:
                cover = self._generated_cover(title_text, self._px(54))
            display_title = title_text + badge
            self.tree.insert("", "end", iid=str(i), image=cover,
                             values=(i + 1, display_title, m["artist"], t, heart),
                             tags=("playing",) if p == cur else ())
            if not hasattr(self, "_library_cover_refs"):
                self._library_cover_refs = {}
            self._library_cover_refs[str(i)] = cover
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
        if 0 <= i < len(self.view_paths) and self.view_paths[i] in self.core.playlists.get(self.liked_playlist, []):
            tags.append("heart_liked")
        elif iid == self._hover:
            tags.append("heart_hover")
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
                i = int(x)
                if 0 <= i < len(self.view_paths):
                    p = self.view_paths[i]
                    liked = p in self.core.playlists.get(self.liked_playlist, [])
                    vals = list(self.tree.item(x, "values"))
                    vals[4] = "♥" if liked else ("♡" if x == iid else "")
                    self.tree.item(x, values=vals, tags=self._tags_for(x))

    def _on_tree_click(self, event):
        row = self.tree.identify_row(event.y)
        col = self.tree.identify_column(event.x)
        if row and col == "#5":
            idx = int(row)
            if 0 <= idx < len(self.view_paths):
                self._toggle_like(self.view_paths[idx])
                return "break"

    def _toggle_like(self, path):
        liked = self.core.playlists.setdefault(self.liked_playlist, [])
        if path in liked:
            liked.remove(path)
            self.status("Removed from My liked songs")
        else:
            if path in self.core.meta and path not in liked:
                liked.append(path)
            self.status("Added to My liked songs")
        self.core.save()
        self._refresh_nav()
        self._refresh_list()

    @staticmethod
    def _stream_key(value):
        value = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
        value = value.casefold().replace("&", " and ")
        return re.sub(r"[^a-z0-9]+", " ", value).strip()

    def _song_stream_count(self, meta):
        """Look up lifetime Spotify streams by normalized title AND artist."""
        title = self._stream_key(meta.get("title", ""))
        artist = self._stream_key(meta.get("artist", ""))
        if not title or not artist:
            return None
        exact = self._kworb_streams.get((title, artist))
        if exact is not None:
            return exact
        # Local tags often include featured artists or multiple credited names,
        # while Kworb's all-time list may store only the primary artist.
        candidates = []
        for credited in re.split(r";|,|\s+feat(?:uring)?\.?\s+|\s+ft\.?\s+|\s*&\s*", artist):
            credited = credited.strip()
            if credited:
                value = self._kworb_streams.get((title, credited))
                if value is not None:
                    candidates.append(value)
        if candidates:
            return max(candidates)
        # Match a primary-artist prefix only when the song title is an exact match.
        for (known_title, known_artist), value in self._kworb_streams.items():
            if known_title == title and (
                artist.startswith(known_artist + " ") or
                known_artist.startswith(artist + " ")
            ):
                return value
        return None

    def _load_kworb_cache(self):
        try:
            cache_path = os.path.join(os.path.dirname(DATA_FILE), "kworb_streams.json")
            with open(cache_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if isinstance(payload, dict):
                self._kworb_streams = {
                    tuple(k.split("|", 1)): int(v)
                    for k, v in payload.get("tracks", {}).items()
                    if "|" in k and str(v).isdigit()
                }
                self._kworb_loaded = bool(self._kworb_streams)
                if self._kworb_loaded:
                    self._refresh_list()
        except Exception:
            pass

    def _start_kworb_sync(self):
        if self._kworb_refreshing:
            return
        self._kworb_refreshing = True
        def worker():
            try:
                request = urllib.request.Request(
                    "https://kworb.net/spotify/songs.html",
                    headers={"User-Agent": "tune25/1.3.9 (music library stream lookup)",
                             "Cache-Control": "no-cache"})
                with urllib.request.urlopen(request, timeout=35) as response:
                    page = response.read().decode("utf-8", "replace")
                tracks = {}
                for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", page, re.I | re.S):
                    cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.I | re.S)
                    if len(cells) < 2:
                        continue
                    def clean(raw):
                        return html.unescape(re.sub(r"<[^>]+>", " ", raw)).replace("\xa0", " ").strip()
                    artist_title = re.sub(r"\s+", " ", clean(cells[0]))
                    stream_text = re.sub(r"[^0-9]", "", clean(cells[1]))
                    if " - " not in artist_title or not stream_text:
                        continue
                    artist, title = artist_title.split(" - ", 1)
                    key = (self._stream_key(title), self._stream_key(artist))
                    if all(key):
                        tracks[key] = int(stream_text)
                if not tracks:
                    raise ValueError("Kworb returned no readable track rows")
                self._kworb_q.put(("ok", tracks))
            except Exception as exc:
                self._kworb_q.put(("error", str(exc)))
        threading.Thread(target=worker, name="tune25-kworb", daemon=True).start()

    def _poll_kworb(self):
        try:
            while True:
                status, payload = self._kworb_q.get_nowait()
                self._kworb_refreshing = False
                if status == "ok":
                    self._kworb_streams = payload
                    self._kworb_loaded = True
                    try:
                        cache_path = os.path.join(os.path.dirname(DATA_FILE), "kworb_streams.json")
                        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
                        temp = cache_path + ".tmp"
                        with open(temp, "w", encoding="utf-8") as f:
                            json.dump({"updated": int(time.time()),
                                       "tracks": {t + "|" + a: n for (t, a), n in payload.items()}},
                                      f, ensure_ascii=False)
                        os.replace(temp, cache_path)
                    except Exception:
                        pass
                    self._refresh_list()
                    self.status("Kworb Spotify stream totals updated · %d tracks indexed" % len(payload), 9000)
                else:
                    self.status("Couldn't refresh Kworb stream data; using saved results. " + shorten(payload, 90), 9000)
        except queue.Empty:
            pass
        finally:
            try:
                if self.root.winfo_exists():
                    self.root.after(1000, self._poll_kworb)
            except Exception:
                pass

    @staticmethod
    def _song_rarity(streams):
        if streams is None:
            return "UNRANKED"
        if streams >= 10_000_000:
            return "LEGENDARY"
        if streams >= 1_000_000:
            return "EPIC"
        if streams >= 100_000:
            return "RARE"
        if streams >= 10_000:
            return "COOL"
        return "COMMON"

    def _song_badges(self, meta):
        streams = self._song_stream_count(meta)
        return (["#1", self._song_rarity(streams)] if streams is not None else [])

    def _has_number_one_badge(self, meta):
        return self._song_stream_count(meta) is not None

    def _cover_photo(self, path, size):
        if not path or not os.path.isfile(path):
            return None
        try:
            stamp = os.path.getmtime(path)
            key = (path, int(size), stamp)
            if key in self._album_photo_cache:
                return self._album_photo_cache[key]
            from PIL import Image, ImageTk, ImageOps
            raw = embedded_cover_bytes(path)
            if not raw:
                return None
            image = Image.open(io.BytesIO(raw)).convert("RGB")
            resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
            image = ImageOps.fit(image, (int(size), int(size)), method=resampling)
            photo = ImageTk.PhotoImage(image)
            if len(self._album_photo_cache) >= 8:
                self._album_photo_cache.pop(next(iter(self._album_photo_cache)))
            self._album_photo_cache[key] = photo
            return photo
        except Exception:
            return None

    def _paint_cover(self, canvas, title, path, size):
        canvas.delete("all")
        photo = self._cover_photo(path, size)
        if photo is not None:
            canvas.create_image(size // 2, size // 2, image=photo)
            canvas._cover_photo_ref = photo
        else:
            canvas._cover_photo_ref = None
            canvas.create_rectangle(0, 0, size, size,
                                    fill=art_color(title) if title else FIELD, width=0)
            if title:
                canvas.create_text(size // 2, size // 2, text=title[:1].upper(),
                                   fill=FG, font=self.f_title)

    def _generated_cover(self, title, size):
        """Create a consistent fallback sleeve when a file has no embedded artwork."""
        try:
            from PIL import Image, ImageDraw, ImageFont, ImageTk
            base = art_color(title or "tune25")
            image = Image.new("RGB", (size, size), base)
            draw = ImageDraw.Draw(image)
            draw.rectangle((2, 2, size - 3, size - 3), outline="#FFFFFF", width=max(1, size // 45))
            letter = (title or "♫")[:1].upper()
            try:
                font = ImageFont.truetype("segoeui.ttf", max(12, size // 2))
            except Exception:
                font = ImageFont.load_default()
            box = draw.textbbox((0, 0), letter, font=font)
            draw.text(((size - (box[2] - box[0])) // 2, (size - (box[3] - box[1])) // 2),
                      letter, fill="#FFFFFF", font=font)
            return ImageTk.PhotoImage(image)
        except Exception:
            return None

    def _library_badge_photo(self, path, title, size, rarity):
        """Create album art with a genuinely coloured, rounded #1 badge."""
        try:
            from PIL import Image, ImageDraw, ImageFont, ImageTk, ImageOps
            raw = embedded_cover_bytes(path) if path and os.path.isfile(path) else None
            if raw:
                base = Image.open(io.BytesIO(raw)).convert("RGB")
            else:
                base = Image.new("RGB", (size, size), art_color(title or "tune25"))
                d = ImageDraw.Draw(base)
                d.ellipse((size * .18, size * .18, size * .82, size * .82), fill="#FFFFFF")
            resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
            base = ImageOps.fit(base, (size, size), method=resampling)
            badge_h = self._px(18)
            image = Image.new("RGB", (size, size + badge_h), BG)
            image.paste(base, (0, 0))
            draw = ImageDraw.Draw(image)
            colors = {
                "COMMON": "#35D39A", "COOL": "#45B8FF", "RARE": "#FF78B7",
                "EPIC": "#B18CFF", "LEGENDARY": "#FFC857",
            }
            color = colors.get(rarity, "#35D39A")
            pad = max(2, self._px(3))
            top = size + self._px(2)
            draw.rounded_rectangle((pad, top, size - pad, size + badge_h - 1),
                                   radius=max(3, self._px(5)), fill=color)
            try:
                font = ImageFont.truetype("segoeuib.ttf", max(8, self._px(9)))
            except Exception:
                font = ImageFont.load_default()
            label = "#1"
            box = draw.textbbox((0, 0), label, font=font)
            draw.text(((size - (box[2] - box[0])) / 2,
                       top + (badge_h - (box[3] - box[1])) / 2 - box[1]),
                      label, fill="#111426", font=font)
            return ImageTk.PhotoImage(image)
        except Exception:
            return None

    def _set_art(self, title, path=None):
        self._paint_cover(self.art, title, path, self.art_size)

    def _set_lyrics_cover(self, path, title):
        self._paint_cover(self.lyrics_cover, title, path, 156)

    def _refresh_queue_preview(self):
        if not hasattr(self, "lyrics_next"):
            return
        upcoming = self.core.up_next()
        if not upcoming:
            self.lyrics_next.configure(text="Queue finished")
            self.lyrics_next_art.delete("all")
            self.lyrics_next_art.create_text(34, 34, text="♫", fill=MUTED,
                                             font=("Segoe UI", 22, "bold"))
        else:
            info = self.core.info(upcoming)
            artist = info.get("artist") or "Unknown artist"
            self.lyrics_next.configure(text="%s\n%s" % (info.get("title", "Untitled"), artist))
            self._paint_cover(self.lyrics_next_art, info.get("title", ""), upcoming, 68)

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
                    "The files on your computer are NOT deleted.\n\n"
                    "You can use Undo last deletion to restore them." % len(paths)):
                return
            self.core.remove_from_library(paths)
        else:
            # Playlist-only removals are also undoable without deleting library songs.
            snapshot = {
                "library": list(self.core.library),
                "meta": {p: dict(m) for p, m in self.core.meta.items()},
                "playlists": {n: list(items) for n, items in self.core.playlists.items()},
            }
            self.core._undo_state = snapshot
            self.core.remove_from_playlist(self.view, paths)
        self._refresh_list()
        self.status("Removed. Use “Undo last deletion” to restore.")

    def delete_all_songs(self):
        if self.view is not None:
            self.status("Open Library first to delete all songs.")
            return
        count = len(self.core.library)
        if not count:
            self.status("Your library is already empty.")
            return
        if not self.mb.askyesno(
                APP_NAME,
                "Delete ALL %d songs from your tune25 library?\n\n"
                "This also clears playlist entries, but does NOT delete audio "
                "files from your computer. You can undo this once." % count):
            return
        self.core.delete_all_library()
        self._refresh_nav()
        self._refresh_list()
        self.status("Deleted all %d songs. Use “Undo last deletion” to restore them." % count, 10000)

    def undo_deletion(self):
        if not self.core.undo_last_removal():
            self.status("Nothing to undo.")
            return
        self._refresh_nav()
        self._refresh_list()
        self.status("Last deletion undone. Your songs and playlists are restored.", 8000)

    def delete_duplicate_songs(self):
        if self.view is not None:
            self.status("Open Library first to delete duplicate songs.")
            return
        # Match normalized title + artist metadata; preserve the first library copy.
        seen = set()
        duplicates = []
        for path in self.core.library:
            info = self.core.info(path)
            title = " ".join(str(info.get("title", "")).casefold().split())
            artist = " ".join(str(info.get("artist", "")).casefold().split())
            if not title:
                title = os.path.splitext(os.path.basename(path))[0].casefold().strip()
            key = (title, artist)
            if key in seen:
                duplicates.append(path)
            else:
                seen.add(key)
        if not duplicates:
            self.status("No duplicate songs found.")
            return
        if not self.mb.askyesno(
                APP_NAME,
                "Delete %d duplicate song entr%s from your library?\n\n"
                "One copy of each matching title and artist will be kept. "
                "Audio files on your computer will NOT be deleted. "
                "You can undo this once." %
                (len(duplicates), "y" if len(duplicates) == 1 else "ies")):
            return
        self.core.remove_from_library(duplicates)
        self._refresh_nav()
        self._refresh_list()
        self.status("Removed %d duplicate entr%s. Use Undo last deletion to restore." %
                    (len(duplicates), "y" if len(duplicates) == 1 else "ies"), 10000)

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

    def open_free_music(self):
        """Browse Internet Archive audio records carrying a Creative Commons licence."""
        tk = self.tk
        win = tk.Toplevel(self.root)
        win.title("tune25  /  Free licensed music")
        win.configure(bg=BG)
        win.geometry("850x570")
        win.minsize(680, 460)
        win.transient(self.root)
        win.grab_set()
        tk.Label(win, text="FREE & OPEN MUSIC", bg=BG, fg=ACCENT,
                 font=("Segoe UI", 22, "bold")).pack(anchor="w", padx=24, pady=(22, 2))
        tk.Label(win, text="Search Internet Archive audio with a visible Creative Commons licence.",
                 bg=BG, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w", padx=25, pady=(0, 14))
        search_row = tk.Frame(win, bg=BG)
        search_row.pack(fill="x", padx=24, pady=(0, 12))
        query_v = tk.StringVar()
        search_entry = tk.Entry(search_row, textvariable=query_v, bg=FIELD, fg=FG,
                                insertbackground=FG, relief="flat",
                                font=("Segoe UI", 10))
        search_entry.pack(side="left", fill="x", expand=True, ipady=10, padx=(0, 8))
        status_v = tk.StringVar(value="Search tracks, artists or styles.")
        tk.Label(win, textvariable=status_v, bg=BG, fg=MUTED,
                 font=("Segoe UI", 8), anchor="w").pack(fill="x", padx=25, pady=(0, 7))
        table_frame = tk.Frame(win, bg=PANEL)
        table_frame.pack(fill="both", expand=True, padx=24, pady=(0, 12))
        columns = ("title", "artist", "licence")
        table = self.ttk.Treeview(table_frame, columns=columns, show="headings",
                                  selectmode="browse")
        table.heading("title", text="TRACK")
        table.heading("artist", text="ARTIST / CREATOR")
        table.heading("licence", text="LICENCE")
        table.column("title", width=300, minwidth=160)
        table.column("artist", width=190, minwidth=110)
        table.column("licence", width=220, minwidth=130)
        scroll = self.ttk.Scrollbar(table_frame, orient="vertical", command=table.yview)
        table.configure(yscrollcommand=scroll.set)
        table.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        bottom = tk.Frame(win, bg=BG)
        bottom.pack(fill="x", padx=24, pady=(0, 20))
        state = {"items": [], "page": 1, "total": 0}

        def render(items, message):
            if not win.winfo_exists():
                return
            state["items"] = items
            table.delete(*table.get_children())
            for i, item in enumerate(items):
                licence = item.get("licenseurl", "")
                slug = os.path.basename(urllib.parse.urlparse(licence).path.rstrip("/")) or "CC"
                table.insert("", "end", iid=str(i),
                             values=(item.get("title") or "Untitled",
                                     item.get("creator") or "Unknown",
                                     slug.upper()))
            status_v.set(message)

        def do_search(_event=None):
            query = query_v.get().strip()
            status_v.set("Searching the licensed catalogue…")
            table.delete(*table.get_children())
            def worker():
                try:
                    q = "mediatype:audio AND licenseurl:creativecommons.org"
                    if query:
                        safe = query.replace("\\", " ").replace('"', " ").strip()
                        q += ' AND (title:"%s" OR creator:"%s")' % (safe, safe)
                    params = [
                        ("q", q), ("rows", "100"), ("page", str(state["page"])), ("output", "json"),
                        ("sort[]", "downloads desc"),
                        ("fl[]", "identifier"), ("fl[]", "title"),
                        ("fl[]", "creator"), ("fl[]", "licenseurl"),
                    ]
                    url = "https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(params)
                    req = urllib.request.Request(url, headers={"User-Agent": "tune25/1.2.2"})
                    with urllib.request.urlopen(req, timeout=20) as response:
                        data = json.loads(response.read().decode("utf-8", errors="replace"))
                    response_data = data.get("response", {})
                    docs = response_data.get("docs", [])
                    total = int(response_data.get("numFound", 0) or 0)
                    items = []
                    for item in docs:
                        licence = str(item.get("licenseurl") or "")
                        host = (urllib.parse.urlparse(licence).hostname or "").lower()
                        path = urllib.parse.urlparse(licence).path.lower()
                        if host not in ("creativecommons.org", "www.creativecommons.org"):
                            continue
                        if not (path.startswith("/licenses/") or path.startswith("/publicdomain/zero/")
                                or path.startswith("/publicdomain/mark/")):
                            continue
                        items.append(item)
                    message = "%d tracks shown • %d catalogue results • page %d. Check each licence before reuse." % (len(items), total, state["page"])
                    self.root.after(0, lambda: (state.update({"total": total}), render(items, message), page_label.configure(text="PAGE %d" % state["page"])))
                except Exception as exc:
                    message = "Search failed: %s" % shorten(exc, 150)
                    self.root.after(0, lambda msg=message: render([], msg))
            threading.Thread(target=worker, daemon=True).start()

        def open_licence():
            selected = table.selection()
            if not selected:
                return
            item = state["items"][int(selected[0])]
            link = item.get("licenseurl", "")
            if link:
                webbrowser.open(link)

        def download_selected():
            selected = table.selection()
            if not selected:
                status_v.set("Choose a track first.")
                return
            item = state["items"][int(selected[0])]
            identifier = item.get("identifier")
            licence = item.get("licenseurl", "")
            status_v.set("Checking item files and licence…")
            def worker():
                try:
                    if not identifier:
                        raise DownloadError("The catalogue record has no item identifier.")
                    details = _http_json("https://archive.org/metadata/" + urllib.parse.quote(identifier, safe=""))
                    files = details.get("files", [])
                    candidates = []
                    for entry in files:
                        name = str(entry.get("name", ""))
                        ext = os.path.splitext(name)[1].lower()
                        if ext in AUDIO_EXT and not entry.get("private"):
                            candidates.append(entry)
                    if not candidates:
                        raise DownloadError("This record has no downloadable MP3, OGG, WAV or FLAC file.")
                    def file_rank(entry):
                        try:
                            file_size = int(entry.get("size") or 0)
                        except (TypeError, ValueError):
                            file_size = 0
                        return (
                            entry.get("source") != "original",
                            os.path.splitext(str(entry.get("name", "")))[1].lower() != ".mp3",
                            file_size > MAX_DOWNLOAD,
                        )
                    candidates.sort(key=file_rank)
                    filename = str(candidates[0]["name"])
                    url = "https://archive.org/download/%s/%s" % (
                        urllib.parse.quote(identifier, safe=""),
                        urllib.parse.quote(filename, safe=""))
                    path = download_audio(url, DOWNLOAD_DIR)
                    def completed():
                        if not win.winfo_exists():
                            return
                        self._add([path])
                        if path in self.core.meta:
                            self.core.meta[path]["licenseurl"] = licence
                            self.core.meta[path]["source_url"] = "https://archive.org/details/" + identifier
                            self.core.save()
                        self.status("Added Creative Commons music: %s" % os.path.basename(path), 7000)
                        status_v.set("Added to your tune25 library. Licence/source details are saved with this track; check attribution terms.")
                    self.root.after(0, completed)
                except Exception as exc:
                    message = "Download failed: %s" % shorten(exc, 150)
                    self.root.after(0, lambda msg=message: status_v.set(msg))
            threading.Thread(target=worker, daemon=True).start()

        tk.Button(search_row, text="SEARCH", command=do_search, bg=ACCENT, fg="#071014",
                  activebackground=ACCENT, relief="flat", bd=0, padx=18, pady=9,
                  cursor="hand2", font=("Segoe UI", 9, "bold")).pack(side="right")
        tk.Button(bottom, text="OPEN LICENCE", command=open_licence, bg=FIELD, fg=FG,
                  activebackground=SEL, relief="flat", bd=0, padx=14, pady=10,
                  cursor="hand2", font=("Segoe UI", 9, "bold")).pack(side="left")
        tk.Button(bottom, text="DOWNLOAD TO MY LIBRARY  ↓", command=download_selected,
                  bg=ACCENT, fg="#071014", activebackground=ACCENT,
                  relief="flat", bd=0, padx=18, pady=10,
                  cursor="hand2", font=("Segoe UI", 9, "bold")).pack(side="right")
        page_controls = tk.Frame(bottom, bg=BG)
        page_controls.pack(side="left", padx=(12, 0))
        page_label = tk.Label(page_controls, text="PAGE 1", bg=BG, fg=MUTED,
                              font=("Segoe UI", 8, "bold"))
        page_label.pack(side="left", padx=8)
        def change_page(delta):
            maximum = max(1, (state["total"] + 99) // 100)
            state["page"] = max(1, min(maximum, state["page"] + delta))
            do_search()
        tk.Button(page_controls, text="← PREVIOUS", command=lambda: change_page(-1),
                  bg=FIELD, fg=FG, relief="flat", bd=0, padx=9, pady=8).pack(side="left")
        tk.Button(page_controls, text="NEXT →", command=lambda: change_page(1),
                  bg=FIELD, fg=FG, relief="flat", bd=0, padx=9, pady=8).pack(side="left", padx=(5, 0))
        search_entry.bind("<Return>", lambda _e: (state.update({"page": 1}), do_search()))
        do_search()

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

    # ---- lyrics --------------------------------------------------------------
    def _change_lyrics_size(self, delta):
        """Let listeners resize the lyrics text without reopening the panel."""
        self._lyrics_font_size = max(8, min(28, self._lyrics_font_size + delta))
        self.lyrics_text.configure(
            font=(self.f_norm.actual("family"), self._lyrics_font_size, "bold"))

    def _start_lyrics_resize(self, event):
        self._lyrics_resize_start = event.x_root
        self._lyrics_resize_width = self._lyrics_panel_width

    def _drag_lyrics_resize(self, event):
        # Dragging the divider left widens the lyrics panel; right narrows it.
        delta = self._lyrics_resize_start - event.x_root
        minimum = self._px(210)
        maximum = min(self._px(620), int(self.root.winfo_width() * 0.55))
        self._lyrics_panel_width = max(minimum, min(maximum, self._lyrics_resize_width + delta))
        self.lyrics_panel.configure(width=self._lyrics_panel_width)
        self.root.update_idletasks()

    def _poll_lyrics(self):
        """Run lyric UI updates on Tk's main thread, never from the network worker."""
        try:
            while True:
                callback = self._lyrics_q.get_nowait()
                try:
                    callback()
                except Exception as exc:
                    self.status("Lyrics display error: %s" % shorten(exc, 70), 7000)
        except queue.Empty:
            pass
        except Exception as exc:
            try:
                self.status("Lyrics update error: %s" % shorten(exc, 70), 7000)
            except Exception:
                pass
        finally:
            try:
                if self.root.winfo_exists():
                    self.root.after(100, self._poll_lyrics)
            except Exception:
                pass

    def toggle_lyrics_compact(self):
        """Toggle a small, lyrics-only window without interrupting playback."""
        if not getattr(self, "_lyrics_compact", False):
            if not self.lyrics_panel.winfo_ismapped():
                self.open_lyrics()
                if not self.lyrics_panel.winfo_ismapped():
                    return
            self._lyrics_normal_geometry = self.root.geometry()
            self._lyrics_compact = True
            for widget in (self.sidebar_frame, self.main_frame, self.player_bar,
                           self.lyrics_sash):
                widget.grid_remove()
            for column in range(4):
                self.root.grid_columnconfigure(column, weight=0, minsize=0)
            self.root.grid_columnconfigure(0, weight=1)
            self.root.grid_rowconfigure(0, weight=1)
            self.root.grid_rowconfigure(1, weight=0, minsize=0)
            self.lyrics_panel.configure(width=self._px(460))
            self.lyrics_panel.grid(row=0, column=0, columnspan=4, sticky="nsew")
            self.lyrics_panel.tkraise()
            self.root.minsize(self._px(300), self._px(320))
            self.root.geometry("%dx%d" % (self._px(460), self._px(680)))
            self.lyrics_compact_button.configure(text="FULL")
            self.root.update_idletasks()
        else:
            self._lyrics_compact = False
            self.lyrics_panel.grid_remove()
            self.sidebar_frame.grid(row=0, column=0, sticky="ns")
            self.main_frame.grid(row=0, column=1, sticky="nsew")
            self.player_bar.grid(row=1, column=0, columnspan=3, sticky="ew")
            self.root.grid_columnconfigure(0, weight=0)
            self.root.grid_columnconfigure(1, weight=1)
            self.root.grid_columnconfigure(2, weight=0)
            self.root.grid_columnconfigure(3, weight=0)
            self.root.grid_rowconfigure(0, weight=1)
            self.root.grid_rowconfigure(1, weight=0)
            self.root.minsize(self._px(1120), self._px(700))
            if self._lyrics_normal_geometry:
                self.root.geometry(self._lyrics_normal_geometry)
            self.lyrics_sash.grid(row=0, column=2, sticky="ns")
            self.lyrics_panel.configure(width=self._lyrics_panel_width)
            self.lyrics_panel.grid(row=0, column=3, sticky="nsew")
            self.lyrics_panel.tkraise()
            self.lyrics_compact_button.configure(text="MINI")
            self.root.update_idletasks()

    def close_lyrics(self):
        if getattr(self, "_lyrics_compact", False):
            self.toggle_lyrics_compact()
        self._lyrics_request += 1
        if self._lyrics_job:
            try:
                self.root.after_cancel(self._lyrics_job)
            except Exception:
                pass
            self._lyrics_job = None
        self.lyrics_panel.grid_remove()
        self.lyrics_sash.grid_remove()
        self._lyrics_job = None

    def open_showcase(self):
        """Show album artwork and the next track, leaving the lyrics area blank."""
        path = self.core.current() if self.loaded else None
        if not path:
            return
        self.lyrics_sash.grid(row=0, column=2, sticky="ns")
        self.lyrics_panel.configure(width=self._lyrics_panel_width)
        self.lyrics_panel.grid(row=0, column=3, sticky="nsew")
        self.lyrics_panel.tkraise()
        self.root.update_idletasks()
        info = self.core.info(path)
        title, artist = info.get("title", ""), info.get("artist", "")
        self.lyrics_song.configure(text=title or os.path.basename(path))
        self.lyrics_artist.configure(text=artist or "Unknown artist")
        self._set_lyrics_cover(path, title)
        self._refresh_queue_preview()
        self.lyrics_cover.grid()
        self.lyrics_song.grid()
        self.lyrics_artist.grid()
        self.lyrics_next_card.grid()
        self.lyrics_text.configure(state="normal")
        self.lyrics_text.delete("1.0", "end")
        self.lyrics_text.configure(state="disabled")
        self._lyrics_path = path

    def open_lyrics(self, show_up_next=False):
        """Show lyrics in the right panel, optionally keeping the up-next card visible."""
        path = self.core.current() if self.loaded else None
        if not path:
            selected = self._selected_paths()
            if selected:
                path = selected[0]
        if not path:
            self.status("Play or select a song first to view its lyrics.")
            return
        self.lyrics_sash.grid(row=0, column=2, sticky="ns")
        self.lyrics_panel.configure(width=self._lyrics_panel_width)
        self.lyrics_panel.grid(row=0, column=3, sticky="nsew")
        self.lyrics_panel.tkraise()
        self.root.update_idletasks()
        self._lyrics_path = path
        self._lyrics_lines = []
        self._lyrics_last = -1
        self._lyrics_request += 1
        request_id = self._lyrics_request
        info = self.core.info(path)
        title, artist = info.get("title", ""), info.get("artist", "")
        self.lyrics_song.configure(text=title or os.path.basename(path))
        self.lyrics_artist.configure(text=artist or "Unknown artist")
        self._set_lyrics_cover(path, title)
        if show_up_next:
            self.lyrics_cover.grid()
            self.lyrics_song.grid()
            self.lyrics_artist.grid()
            self.lyrics_next_card.grid()
        else:
            # Hide artwork and queue rows in lyrics-only mode so the text
            # receives the available panel height.
            self.lyrics_cover.grid_remove()
            self.lyrics_song.grid_remove()
            self.lyrics_artist.grid_remove()
            self.lyrics_next_card.grid_remove()
        self._refresh_queue_preview()
        # lyrics_text is already packed inside lyric_body; never switch it to grid().
        text = self.lyrics_text
        text.configure(state="normal")
        text.delete("1.0", "end")
        text.insert("1.0", "Looking for lyrics…", "muted")
        text.configure(state="disabled")
        text.see("1.0")

        def show_result(result):
            if request_id != self._lyrics_request or self._lyrics_path != path:
                return
            plain, synced, source = result
            timed = parse_lrc(synced) if synced else []
            display = timed if timed else [(None, line) for line in plain.splitlines()]
            if not display:
                display = [(None, "No lyrics were provided by the source.")]
            self._lyrics_lines = display
            text.configure(state="normal")
            text.delete("1.0", "end")
            for line_index, (stamp, line) in enumerate(display, start=1):
                text.insert("end", (line or "♪") + "\n", ("normal",))
                # Synced LRC lines are clickable: selecting one seeks playback
                # directly to that line's timestamp. Plain lyrics have no timing
                # metadata, so they remain readable but cannot be seek targets.
                if stamp is not None:
                    tag = "lyric_seek_%d" % line_index
                    text.tag_add(tag, "%d.0" % line_index, "%d.end" % line_index)
                    text.tag_configure(tag, underline=False)
                    text.tag_bind(
                        tag, "<Button-1>",
                        lambda event, target=stamp, lyric_path=path:
                            self._seek_from_lyrics(lyric_path, target))
                    text.tag_bind(
                        tag, "<Enter>",
                        lambda _event: text.configure(cursor="hand2"))
                    text.tag_bind(
                        tag, "<Leave>",
                        lambda _event: text.configure(cursor=""))
            text.insert("end", "\nLyrics source: %s" % source, ("muted",))
            if timed:
                text.insert("end", "\nClick any lyric line to jump to that moment.", ("muted",))
            else:
                text.insert("end", "\nThese lyrics are not time-synced, so line seeking is unavailable.", ("muted",))
            text.configure(state="disabled")
            text.see("1.0")
            self.lyrics_panel.tkraise()
            if timed:
                self._update_lyrics_highlight(path)

        def worker():
            try:
                result = fetch_lyrics(title, artist)
                self._lyrics_q.put(lambda result=result: show_result(result))
            except Exception as exc:
                message = str(exc)
                def show_error():
                    if request_id != self._lyrics_request or self._lyrics_path != path:
                        return
                    text.configure(state="normal")
                    text.delete("1.0", "end")
                    text.insert("1.0", message + "\n\nCheck your internet connection or try another song.", "muted")
                    text.configure(state="disabled")
                self._lyrics_q.put(show_error)
        threading.Thread(target=worker, daemon=True).start()

    def _seek_from_lyrics(self, path, timestamp):
        """Jump playback to a clicked timestamp in the synced lyrics panel."""
        try:
            target = max(0.0, float(timestamp))
            if self.loaded and self.core.current() == path:
                self._seek_to(target)
            else:
                # A song can be selected in the library before it is playing.
                # Start that track at the clicked lyric rather than requiring a
                # separate click on the bottom seek bar first.
                self._play_path(path, target)
            self.status("Jumped to %s." % fmt_time(target))
        except Exception as exc:
            self.status("Couldn't jump to that lyric: %s" % shorten(exc, 60))
        return "break"

    def _update_lyrics_highlight(self, path):
        if (self._lyrics_path != path or not self._lyrics_lines
                or not self.lyrics_panel.winfo_ismapped()):
            return
        timed = self._lyrics_lines
        if timed[0][0] is None:
            return
        if self.loaded and self._lyrics_path == path:
            pos = self.clock.position()
            active = -1
            for i, (stamp, _line) in enumerate(timed):
                if stamp is not None and stamp <= pos:
                    active = i
                else:
                    break
            if active >= 0 and active != self._lyrics_last:
                text = self.lyrics_text
                text.configure(state="normal")
                text.tag_remove("current", "1.0", "end")
                text.tag_add("current", "%d.0" % (active + 1), "%d.end" % (active + 1))
                text.see("%d.0" % (active + 1))
                text.configure(state="disabled")
                self._lyrics_last = active
            self._lyrics_job = self.root.after(250, lambda: self._update_lyrics_highlight(path))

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
            self._set_art(m["title"], path)
            self._refresh_queue_preview()
            self.t_tot.configure(text=fmt_time(self.length) if self.length > 0 else "--:--")
            self._time_text = ("", "")
            self._refresh_buttons()
            self._mark_playing()
            self.open_showcase()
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
        self._refresh_queue_preview()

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

    def _vol_scale(self, value):
        frac = max(0.0, min(1.0, float(value) / 100.0))
        self.core.volume = frac
        self.audio.set_volume(frac)
        self.vol_value.configure(text="%d%%" % round(frac * 100))

    def _vol_drag(self, frac):
        # Keep the thumb and audio gain in sync continuously while dragging.
        self.vol.frac = min(1.0, max(0.0, float(frac)))
        self.vol.draw()
        self._vol_scale(self.vol.frac * 100)

    def _vol_commit(self, frac):
        self._vol_drag(frac)
        self.core.save()

    def _key_volume(self, delta):
        v = min(1.0, max(0.0, self.core.volume + delta))
        self.vol.set(v)
        self._vol_scale(v * 100)
        self.core.save()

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
        self.root.after(500, self._poll_kworb)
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
) { throw ('Invalid release version marker: ' + $releaseVersion) }
    Invoke-WebRequest -UseBasicParsing -Headers $headers -Uri $env:TUNE25_RAW -OutFile $env:NEW -TimeoutSec 30
    if ((Get-Item $env:NEW).Length -lt 20000) { throw 'Downloaded app file is unexpectedly small' }
    $downloadedText = [IO.File]::ReadAllText($env:NEW)
    $versionMatch = [regex]::Match($downloadedText, '(?m)^\s*APP_VERSION\s*=\s*["'']([^"'']+)["'']')
    if (-not $versionMatch.Success) { throw 'Downloaded app source has no readable APP_VERSION declaration' }
    $downloadedVersion = $versionMatch.Groups[1].Value.Trim()
    if ($downloadedVersion -ne $env:TUNE25_EXPECTED_VERSION) {
        throw ('Release version says ' + $env:TUNE25_EXPECTED_VERSION + ' but downloaded app source says ' + $downloadedVersion)
    }

    Invoke-WebRequest -UseBasicParsing -Headers $headers -Uri $env:TUNE25_LAUNCHER_RAW -OutFile $env:NEW_LAUNCHER
    if ((Get-Item $env:NEW_LAUNCHER).Length -lt 100) { throw 'Downloaded launcher is unexpectedly small' }

    Copy-Item -Force $env:SCRIPT $env:BACKUP
    Copy-Item -Force $env:LAUNCHER ($env:LAUNCHER_BACKUP)
    Move-Item -Force $env:NEW $env:SCRIPT
    Move-Item -Force $env:NEW_LAUNCHER $env:LAUNCHER
    Start-Process $env:LAUNCHER -WorkingDirectory $env:APP_DIR
    exit 0
}
catch {
    Write-Host ('tune25 update failed: ' + $_.Exception.Message)
    exit 1
}
"""
        ps_text = ps_text.replace('\\\\', '\\')
        try:
            with open(ps_script, "w", encoding="utf-8") as file:
                file.write(ps_text)
            with open(helper, "w", encoding="utf-8") as file:
                file.write(helper_text)
            flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            subprocess.Popen(["cmd.exe", "/c", helper], creationflags=flags, close_fds=True)
            self.status("Installing update… tune25 will reopen automatically.", 10000)
            self._close()
        except Exception as exc:
            self.mb.showerror("Update failed", str(exc), parent=self.root)

    def _load_appearance_settings(self):
        global BG, PANEL, SIDE, BAR, FIELD, SEL, HOVER, NAV_SEL, FG, MUTED, ACCENT
        cfg = self.core.settings
        # Theme palettes. Omega is deliberately true black with a monochrome finish.
        theme = str(cfg.get("theme", "midnight")).strip().lower()
        palettes = {
            "midnight": ("#101426", "#171D32", "#11172A", "#0D1222", "#202B45", "#2B3C59", "#24364D", "#1D3D4B", "#F4F7FC", "#A5B1C7", None),
            "omega": ("#000000", "#080808", "#030303", "#000000", "#111111", "#242424", "#171717", "#1B1B1B", "#FFFFFF", "#929292", "#FFFFFF"),
            "arctic": ("#07121B", "#102331", "#091A27", "#07131E", "#19384A", "#28566B", "#20485B", "#1D4054", "#F0FAFF", "#9CBAC8", "#67D9FF"),
            "rose": ("#160812", "#28101F", "#1C0B17", "#14070F", "#3B1A30", "#63304F", "#48223A", "#512541", "#FFF3FA", "#C9A7B9", "#FF75B7"),
            "emerald": ("#06130F", "#0D211A", "#091912", "#06120D", "#173A2B", "#285A43", "#1F4936", "#1C422F", "#F1FFF7", "#9ABDAA", "#54E6A5"),
        }
        self._theme_name = theme if theme in palettes else "midnight"
        BG, PANEL, SIDE, BAR, FIELD, SEL, HOVER, NAV_SEL, FG, MUTED, theme_accent = palettes[self._theme_name]
        if theme_accent is None:
            saved_accent = str(cfg.get("accent", "#20C997")).strip()
            if saved_accent.lower() in ("#72f2dc", "#72f2dcff", "#ff54c8", "#65f4ff", "#9b7bff"):
                saved_accent = "#20C997"
                cfg["accent"] = saved_accent
            ACCENT = saved_accent or "#9B7BFF"
        else:
            ACCENT = theme_accent
        self._font_family = cfg.get("font", "Segoe UI" if sys.platform == "win32" else "TkDefaultFont")
        self._font_size = int(_clamp(cfg.get("font_size", 10), 8, 20, 10))

    def _wallpaper_native_png(self, path):
        """Convert formats Tk cannot read (notably JPEG) using Windows' built-in imaging."""
        if sys.platform != "win32":
            return None
        try:
            folder = os.path.join(os.path.dirname(DATA_FILE), "wallpapers")
            os.makedirs(folder, exist_ok=True)
            target = os.path.join(
                folder, "tk-" + hashlib.sha256(os.path.abspath(path).encode("utf-8")).hexdigest()[:18] + ".png")
            if not os.path.isfile(target) or os.path.getmtime(target) < os.path.getmtime(path):
                source_ps = os.path.abspath(path).replace("'", "''")
                target_ps = target.replace("'", "''")
                script = (
                    "Add-Type -AssemblyName System.Drawing; "
                    "$im=[System.Drawing.Image]::FromFile('" + source_ps + "'); "
                    "try {$im.Save('" + target_ps + "', [System.Drawing.Imaging.ImageFormat]::Png)} "
                    "finally {$im.Dispose()}"
                )
                subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive",
                     "-ExecutionPolicy", "Bypass", "-Command", script],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=25
                )
            return target if os.path.isfile(target) and os.path.getsize(target) else None
        except Exception:
            return None

    def _apply_wallpaper_image(self):
        """Load the selected image and paint every wallpaper surface."""
        canvases = [
            getattr(self, "wallpaper_background", None),
            getattr(self, "wallpaper_banner", None),
        ]
        canvases = [canvas for canvas in canvases if canvas is not None]
        path = self.core.settings.get("custom_wallpaper", "")
        # Avoid -transparentcolor: it punches holes through the top-level window
        # to the desktop instead of revealing the wallpaper canvas behind widgets.
        self._wallpaper_error = ""
        self._wallpaper_source = None
        self._wallpaper_backend = None
        self._wallpaper_photo = None
        self._wallpaper_photos = {}
        if not canvases:
            self._wallpaper_error = "Wallpaper surfaces are not ready."
            return False
        for canvas in canvases:
            canvas.delete("all")
            canvas.configure(bg=BG)
        if not path:
            return True
        if not os.path.isfile(path):
            self._wallpaper_error = "The saved wallpaper file can't be found."
            return False
        try:
            try:
                from PIL import Image
                self._wallpaper_source = Image.open(path).convert("RGB")
                self._wallpaper_backend = "pillow"
            except ImportError:
                native_path = path
                try:
                    self._wallpaper_source = self.tk.PhotoImage(file=native_path)
                except Exception:
                    native_path = self._wallpaper_native_png(path)
                    if not native_path:
                        raise RuntimeError(
                            "This image needs Pillow or Windows image conversion. "
                            "Run the tune25 launcher so Pillow can be installed."
                        )
                    self._wallpaper_source = self.tk.PhotoImage(file=native_path)
                self._wallpaper_backend = "tk"
            self._render_wallpaper_image()
            return True
        except Exception as exc:
            self._wallpaper_source = None
            self._wallpaper_photo = None
            self._wallpaper_photos = {}
            self._wallpaper_error = "Wallpaper could not be opened: %s" % shorten(exc, 115)
            for canvas in canvases:
                canvas.delete("all")
                canvas.configure(bg=BG)
            return False

    def _render_wallpaper_image(self):
        """Render the same cover-scaled wallpaper into both background canvases."""
        if self._wallpaper_source is None:
            return
        canvases = [
            getattr(self, "wallpaper_background", None),
            getattr(self, "wallpaper_banner", None),
        ]
        photos = {}
        try:
            for canvas in canvases:
                if canvas is None or not canvas.winfo_exists():
                    continue
                width = max(1, canvas.winfo_width())
                height = max(1, canvas.winfo_height())
                if self._wallpaper_backend == "pillow":
                    from PIL import Image, ImageTk, ImageOps
                    resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
                    image = ImageOps.fit(self._wallpaper_source, (width, height), method=resampling)
                    photo = ImageTk.PhotoImage(image)
                else:
                    photo = self._wallpaper_source
                    sw, sh = photo.width(), photo.height()
                    if sw >= width and sh >= height:
                        divisor = max(1, int(min(sw / width, sh / height)))
                        if divisor > 1:
                            photo = photo.subsample(divisor, divisor)
                    else:
                        grow = max(1, int(max(width / max(1, sw), height / max(1, sh)) + 0.999))
                        if grow > 1:
                            photo = photo.zoom(grow, grow)
                canvas.delete("all")
                canvas.create_image(width // 2, height // 2, image=photo, anchor="center")
                photos[str(canvas)] = photo
            self._wallpaper_photos = photos
            self._wallpaper_photo = next(iter(photos.values()), None)
        except Exception as exc:
            self._wallpaper_error = "Wallpaper preview failed: %s" % shorten(exc, 100)

    def _schedule_wallpaper_resize(self, event=None):
        allowed = (self.root, getattr(self, "wallpaper_background", None), getattr(self, "wallpaper_banner", None))
        if event is not None and event.widget not in allowed:
            return
        if self._wallpaper_source is None:
            return
        try:
            if self._wallpaper_resize_job:
                self.root.after_cancel(self._wallpaper_resize_job)
            self._wallpaper_resize_job = self.root.after(280, self._render_wallpaper_image)
        except Exception:
            pass

    def _apply_appearance_live(self):
        """Apply saved appearance to the running player without restarting."""
        old = getattr(self, "_previous_palette", {})
        self._load_appearance_settings()
        palette_keys = ("BG", "PANEL", "SIDE", "BAR", "FIELD", "SEL", "HOVER", "NAV_SEL", "FG", "MUTED", "ACCENT")
        new = {key: globals()[key] for key in palette_keys}
        replacements = {old[k]: new[k] for k in palette_keys if k in old and old[k] != new[k]}
        replacements.update({
            "#17232e": new["FIELD"], "#263541": new["FIELD"],
            "#d9dfe5": new["FG"], "#ff405d": "#ff405d",
        })
        def recolor(widget):
            try:
                options = widget.configure()
            except Exception:
                options = {}
            for option in ("bg", "background", "fg", "foreground", "insertbackground",
                           "selectbackground", "selectforeground", "activebackground",
                           "activeforeground", "highlightbackground", "troughcolor"):
                try:
                    if option in options:
                        current = widget.cget(option)
                        if current in replacements:
                            widget.configure(**{option: replacements[current]})
                except Exception:
                    continue
            try:
                for child in widget.winfo_children():
                    recolor(child)
            except Exception:
                pass
        recolor(self.root)
        try:
            self.f_norm.configure(family=self._font_family, size=self._font_size, weight="normal")
            self.f_bold.configure(family=self._font_family, size=self._font_size, weight="bold")
            self.f_title.configure(family=self._font_family, size=self._font_size + 11, weight="bold")
            self.f_big.configure(family=self._font_family, size=self._font_size + 20, weight="bold")
            self.f_small.configure(family=self._font_family, size=max(8, self._font_size - 1))
            style = self.ttk.Style(self.root)
            style.configure("Treeview", background=PANEL, fieldbackground=PANEL,
                            foreground=FG, font=self.f_norm)
            style.configure("Treeview.Heading", background=FIELD, foreground=MUTED,
                            font=self.f_bold)
            style.configure("Vertical.TScrollbar", background=FIELD,
                            troughcolor=PANEL, arrowcolor=MUTED)
            self.tree.tag_configure("hover", background=HOVER)
            self.tree.tag_configure("playing", foreground=ACCENT)
            self.tree.tag_configure("heart_hover", foreground=FG)
            self.tree.tag_configure("heart_liked", foreground="#FF6B9D")
        except Exception:
            pass
        wallpaper_ok = False
        try:
            self.root.configure(bg=BG)
            wallpaper_ok = self._apply_wallpaper_image()
        except Exception:
            wallpaper_ok = False
        self._previous_palette = new
        try:
            self.root.update_idletasks()
        except Exception:
            pass
        return wallpaper_ok

    def open_settings(self):
        tk = self.tk
        from tkinter import colorchooser, filedialog
        cfg = self.core.settings

        win = tk.Toplevel(self.root)
        win.title("tune25  /  Control Center")
        win.configure(bg=BG)
        win.geometry("1020x760")
        win.minsize(820, 640)
        win.transient(self.root)
        win.grab_set()

        rail = tk.Frame(win, bg=SIDE, width=215)
        rail.pack(side="left", fill="y")
        rail.pack_propagate(False)
        tk.Label(rail, text="✦  tune25", bg=SIDE, fg=FG,
                 font=("Segoe UI", 25, "bold")).pack(anchor="w", padx=22, pady=(27, 1))
        tk.Label(rail, text="THE LISTENING STUDIO", bg=SIDE, fg=ACCENT,
                 font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=25, pady=(0, 30))
        tk.Frame(rail, bg=FIELD, height=1).pack(fill="x", padx=18, pady=(0, 20))
        tk.Label(rail, text="PERSONALIZATION", bg=SIDE, fg=MUTED,
                 font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=22, pady=(0, 10))
        tk.Label(rail, text="✦    Appearance", bg=NAV_SEL, fg=FG,
                 font=("Segoe UI", 10, "bold"), padx=14, pady=13,
                 anchor="w").pack(fill="x", padx=12)
        tk.Label(rail, text="Shape your listening space.\nYour music, library and playlists stay untouched.",
                 bg=SIDE, fg=MUTED, font=("Segoe UI", 9),
                 justify="left", wraplength=172).pack(side="bottom", anchor="w", padx=22, pady=24)

        main = tk.Frame(win, bg=BG)
        main.pack(side="left", fill="both", expand=True)
        header = tk.Frame(main, bg=BG)
        header.pack(fill="x", padx=30, pady=(25, 18))
        titlebox = tk.Frame(header, bg=BG)
        titlebox.pack(side="left", fill="x", expand=True)
        tk.Label(titlebox, text="Make it yours.", bg=BG, fg=FG,
                 font=("Segoe UI", 36, "bold")).pack(anchor="w")
        tk.Label(titlebox, text="A louder, brighter home for your music.",
                 bg=BG, fg=MUTED, font=("Segoe UI", 12)).pack(anchor="w", pady=(5, 0))
        close = tk.Label(header, text="✕", bg=PANEL, fg=MUTED,
                         font=("Segoe UI", 12, "bold"), padx=13, pady=9, cursor="hand2")
        close.pack(side="right", anchor="n")
        close.bind("<Button-1>", lambda e: win.destroy())
        close.bind("<Enter>", lambda e: close.configure(bg=SEL, fg=FG))
        close.bind("<Leave>", lambda e: close.configure(bg=PANEL, fg=MUTED))
        tk.Frame(main, bg=FIELD, height=1).pack(fill="x", padx=30)

        viewport = tk.Frame(main, bg=BG)
        viewport.pack(fill="both", expand=True, padx=(30, 22), pady=(18, 8))
        canvas = tk.Canvas(viewport, bg=BG, highlightthickness=0, bd=0)
        scroll = self.ttk.Scrollbar(viewport, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        content = tk.Frame(canvas, bg=BG)
        content_id = canvas.create_window((0, 0), window=content, anchor="nw")
        content.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(content_id, width=e.width))
        def wheel(event):
            canvas.yview_scroll(int(-event.delta / 120), "units")
        canvas.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", wheel))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))

        custom_wallpaper_v = tk.StringVar(value=cfg.get("custom_wallpaper", ""))
        font_v = tk.StringVar(value=cfg.get("font", self._font_family))
        size_v = tk.IntVar(value=int(cfg.get("font_size", self._font_size)))
        theme_v = tk.StringVar(value=getattr(self, "_theme_name", "midnight"))
        accent_v = tk.StringVar(value=cfg.get("accent", ACCENT))

        def section(text):
            tk.Label(content, text=text, bg=BG, fg=ACCENT,
                     font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(12, 12))
        def card(title, desc):
            box = tk.Frame(content, bg=PANEL, padx=22, pady=19,
                           highlightthickness=1, highlightbackground=SEL)
            box.pack(fill="x", pady=(0, 16))
            tk.Label(box, text=title, bg=PANEL, fg=FG,
                     font=("Segoe UI", 15, "bold")).pack(anchor="w")
            tk.Label(box, text=desc, bg=PANEL, fg=MUTED,
                     font=("Segoe UI", 10), wraplength=650,
                     justify="left").pack(anchor="w", pady=(4, 14))
            return box

        section("01   /   THEMES")
        theme_box = card("Pick your entire tune25 look",
                         "Choose a theme below. Your choice is applied across the player, library, menus and settings when you save.")
        theme_grid = tk.Frame(theme_box, bg=PANEL)
        theme_grid.pack(fill="x")
        theme_names = [
            ("midnight", "MIDNIGHT", "#101426", "#20C997", "#171D32"),
            ("omega", "OMEGA", "#000000", "#FFFFFF", "#080808"),
            ("arctic", "ARCTIC", "#07121B", "#67D9FF", "#102331"),
            ("rose", "ROSE", "#160812", "#FF75B7", "#28101F"),
            ("emerald", "EMERALD", "#06130F", "#54E6A5", "#0D211A"),
        ]
        theme_tiles = {}
        theme_palette = {key: (base, accent, surface) for key, _label, base, accent, surface in theme_names}
        def paint_theme_tiles():
            for key, tile in theme_tiles.items():
                base, accent, surface = theme_palette[key]
                chosen = theme_v.get() == key
                tile.configure(
                    bg=base if chosen else surface,
                    fg=accent,
                    activebackground=base,
                    activeforeground=accent,
                    highlightbackground=accent if chosen else base,
                    highlightthickness=3 if chosen else 1,
                    text=("✓  " if chosen else "     ") + next(x[1] for x in theme_names if x[0] == key)
                )
        def choose_theme(key):
            theme_v.set(key)
            paint_theme_tiles()
            selected_theme_label.configure(text="Selected: " + key.upper())
        for index, (key, label, base, accent, surface) in enumerate(theme_names):
            tile = tk.Button(theme_grid, text=label, command=lambda k=key: choose_theme(k),
                             bg=surface, fg=accent,
                             activebackground=base, activeforeground=accent,
                             relief="flat", bd=0, cursor="hand2",
                             font=("Segoe UI", 10, "bold"), padx=14, pady=17,
                             highlightthickness=1, highlightbackground=base)
            tile.grid(row=index // 3, column=index % 3, sticky="ew",
                      padx=(0, 9), pady=(0, 9))
            theme_tiles[key] = tile
        for column in range(3):
            theme_grid.grid_columnconfigure(column, weight=1)
        selected_theme_label = tk.Label(theme_box, text="",
                                        bg=PANEL, fg=ACCENT,
                                        font=("Segoe UI", 9, "bold"))
        selected_theme_label.pack(anchor="w", pady=(5, 0))
        paint_theme_tiles()
        selected_theme_label.configure(text="Selected: " + theme_v.get().upper())

        section("02   /   ACCENT")
        card("One interface. Your accent.",
             "Choose a signature accent for Midnight. Omega stays pure black and white for a fully monochrome look.")

        section("03   /   ENVIRONMENT")
        wallpaper_box = card("Your own wallpaper",
                             "Your image fills the app background without a dim layer, colour tint, theme overlay, or decorative text.")
        tk.Label(wallpaper_box, text="Choose one image for the full-window background.",
                 bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w", pady=(0, 10))
        custom_row = tk.Frame(wallpaper_box, bg=PANEL)
        custom_row.pack(fill="x", pady=(12, 0))
        custom_name = tk.Label(custom_row,
                               text=(os.path.basename(custom_wallpaper_v.get())
                                     if custom_wallpaper_v.get() else "No custom image selected"),
                               bg=PANEL, fg=MUTED, font=("Segoe UI", 10, "bold"),
                               anchor="w")
        custom_name.pack(side="left", fill="x", expand=True)
        def choose_wallpaper():
            path = filedialog.askopenfilename(
                parent=win, title="Choose a tune25 wallpaper",
                filetypes=[("Wallpaper images", "*.png *.gif *.jpg *.jpeg *.bmp"),
                           ("PNG images", "*.png"), ("GIF images", "*.gif"),
                           ("All files", "*.*")]
            )
            if path:
                custom_wallpaper_v.set(path)
                custom_name.configure(text=os.path.basename(path), fg=ACCENT)
        def clear_wallpaper():
            custom_wallpaper_v.set("")
            custom_name.configure(text="No custom image selected", fg=MUTED)
        tk.Button(custom_row, text="＋  Choose image", command=choose_wallpaper,
                  bg=FIELD, fg=FG, activebackground=SEL, activeforeground=FG,
                  relief="flat", bd=0, cursor="hand2",
                  font=("Segoe UI", 9, "bold"), padx=12, pady=9).pack(side="right", padx=(6, 0))
        tk.Label(wallpaper_box, text="Wallpaper changes the background only. Accent colour stays yours.",
                 bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w", pady=(9, 0))
        tk.Button(custom_row, text="Remove", command=clear_wallpaper,
                  bg=FIELD, fg=MUTED, activebackground=SEL, activeforeground=FG,
                  relief="flat", bd=0, cursor="hand2",
                  font=("Segoe UI", 9), padx=10, pady=9).pack(side="right")

        section("04   /   INTERFACE")
        type_box = card("Typography & scale",
                        "Choose a typeface and adjust the interface size for comfortable listening.")
        type_row = tk.Frame(type_box, bg=PANEL)
        type_row.pack(fill="x", pady=(0, 10))
        tk.Label(type_row, text="Typeface", bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 9)).pack(side="left")
        self.ttk.Combobox(type_row, textvariable=font_v,
                          values=["Segoe UI", "Arial", "Calibri", "Verdana",
                                  "Tahoma", "Trebuchet MS", "Consolas"],
                          state="readonly", width=22).pack(side="right")
        size_row = tk.Frame(type_box, bg=PANEL)
        size_row.pack(fill="x")
        tk.Label(size_row, text="Interface size", bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 9)).pack(side="left")
        size_label = tk.Label(size_row, text=f"{size_v.get()} px", bg=PANEL,
                              fg=ACCENT, font=("Segoe UI", 9, "bold"))
        size_label.pack(side="right")
        tk.Scale(type_box, from_=8, to=20, resolution=1, orient="horizontal",
                 variable=size_v, showvalue=False, bg=PANEL, fg=FG,
                 troughcolor=FIELD, activebackground=ACCENT,
                 highlightthickness=0, bd=0,
                 command=lambda v: size_label.configure(text=f"{int(float(v))} px")
                 ).pack(fill="x", pady=(4, 0))

        section("05   /   SIGNATURE COLOR")
        accent_box = card("Your signature accent",
                           "Give active controls and highlights a color that feels unmistakably yours.")
        accent_row = tk.Frame(accent_box, bg=PANEL)
        accent_row.pack(fill="x")
        swatch = tk.Label(accent_row, text="  ●  ACCENT PREVIEW  ",
                          bg=accent_v.get(), fg="#090611",
                          font=("Segoe UI", 9, "bold"), padx=12, pady=11)
        swatch.pack(side="left")
        def choose_accent():
            chosen = colorchooser.askcolor(color=accent_v.get(), parent=win,
                                            title="Choose your tune25 accent")[1]
            if chosen:
                accent_v.set(chosen)
                swatch.configure(bg=chosen)
                accent_preview.configure(fg=chosen)
        tk.Button(accent_row, text="Choose custom color  ↗", command=choose_accent,
                  bg=FIELD, fg=FG, activebackground=SEL, activeforeground=FG,
                  relief="flat", bd=0, cursor="hand2",
                  font=("Segoe UI", 9, "bold"), padx=14, pady=10).pack(side="right")

        section("06   /   PREVIEW")
        preview = card("A glimpse of your player", "Preview of your chosen accent and interface styling.")
        preview_surface = tk.Frame(preview, bg=FIELD, padx=15, pady=13)
        preview_surface.pack(fill="x")
        accent_preview = tk.Label(preview_surface, text="◈  NOW PLAYING",
                                  bg=FIELD, fg=accent_v.get(),
                                  font=("Segoe UI", 8, "bold"))
        accent_preview.pack(anchor="w")
        tk.Label(preview_surface, text="Midnight City", bg=FIELD, fg=FG,
                 font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(5, 0))
        tk.Label(preview_surface, text="M83   •   Hurry Up, We're Dreaming",
                 bg=FIELD, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w")

        footer = tk.Frame(main, bg=BAR, padx=22, pady=13)
        footer.pack(fill="x", side="bottom")
        tk.Label(footer, text="Your songs and playlists are safe.",
                 bg=BAR, fg=MUTED, font=("Segoe UI", 8)).pack(side="left")
        def save_settings():
            chosen_wallpaper = custom_wallpaper_v.get().strip()
            if chosen_wallpaper and os.path.isfile(chosen_wallpaper):
                wallpaper_dir = os.path.join(os.path.dirname(DATA_FILE), "wallpapers")
                try:
                    os.makedirs(wallpaper_dir, exist_ok=True)
                    source_abs = os.path.abspath(chosen_wallpaper)
                    target_dir = os.path.abspath(wallpaper_dir)
                    if os.path.commonpath((source_abs, target_dir)) != target_dir:
                        ext = os.path.splitext(source_abs)[1].lower()
                        safe_name = hashlib.sha256(source_abs.encode("utf-8")).hexdigest()[:16] + ext
                        target = os.path.join(wallpaper_dir, safe_name)
                        if not os.path.isfile(target):
                            shutil.copy2(source_abs, target)
                        chosen_wallpaper = target
                except Exception as exc:
                    self.mb.showerror("Wallpaper could not be saved",
                                      "tune25 couldn't keep a copy of that image.\n" + str(exc),
                                      parent=win)
                    return
            cfg.update({"custom_wallpaper": chosen_wallpaper,
                        "font": font_v.get(), "font_size": int(size_v.get()),
                        "theme": theme_v.get(),
                        "accent": accent_v.get()})
            self.core.settings = cfg
            saved = self.core.save()
            wallpaper_ok = self._apply_appearance_live()
            win.destroy()
            if not saved:
                self.status("Appearance changed, but settings could not be saved to disk.", 7000)
            elif not wallpaper_ok and self._wallpaper_error:
                self.status(self._wallpaper_error, 9000)
            else:
                self.status("Saved instantly — new look and wallpaper applied.", 6500)
        save = tk.Button(footer, text="SAVE INSTANTLY  ✦", command=save_settings,
                         bg=ACCENT, fg="#090611", activebackground=ACCENT,
                         activeforeground="#090611", relief="flat", bd=0,
                         cursor="hand2", font=("Segoe UI", 9, "bold"),
                         padx=19, pady=11)
        save.pack(side="right")
        save.bind("<Enter>", lambda e: save.configure(bg=FG))
        save.bind("<Leave>", lambda e: save.configure(bg=ACCENT))

    # ---- building the window ---------------------------------------------
    def _px(self, n):
        return int(n * getattr(self, "sc", 1.0))

    def _button(self, parent, text, command, bg, width=None, anchor="center"):
        tk = self.tk
        b = tk.Label(parent, text=text, bg=bg, fg=FG, font=self.f_bold,
                     padx=16, pady=11, cursor="hand2", anchor=anchor,
                     highlightthickness=1, highlightbackground="#29395C",
                     highlightcolor=ACCENT, relief="flat", bd=0)
        if width:
            b.configure(width=width)

        def base_background():
            try:
                return parent.cget("bg")
            except Exception:
                return bg

        b.bind("<Button-1>", lambda e: (b.configure(bg=SEL), command()))
        b.bind("<ButtonRelease-1>", lambda e: b.configure(bg=HOVER))
        b.bind("<Enter>", lambda e: b.configure(bg=HOVER, fg=ACCENT,
                                                 highlightbackground=ACCENT))
        b.bind("<Leave>", lambda e: b.configure(bg=base_background(), fg=FG,
                                                 highlightbackground=SEL))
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
        root.geometry("%dx%d" % (px(1500), px(920)))
        root.minsize(px(1000), px(640))
        root.configure(bg=BG)

        fam = self._font_family
        fs = self._font_size
        self.f_norm = tkfont.Font(family=fam, size=fs)
        self.f_bold = tkfont.Font(family=fam, size=fs, weight="bold")
        self.f_title = tkfont.Font(family=fam, size=fs + 11, weight="bold")
        self.f_big = tkfont.Font(family=fam, size=fs + 20, weight="bold")
        self.f_small = tkfont.Font(family=fam, size=max(8, fs - 1))

        root.grid_rowconfigure(0, weight=1)
        root.grid_columnconfigure(1, weight=1)
        root.grid_columnconfigure(2, weight=0)
        root.grid_columnconfigure(3, weight=0)

        # Full-window wallpaper image, behind the player interface.
        self.wallpaper_background = tk.Canvas(root, bg=BG, highlightthickness=0, bd=0)
        self.wallpaper_background.place(x=0, y=0, relwidth=1, relheight=1)
        self.wallpaper_background.tk.call("lower", self.wallpaper_background._w)
        self.wallpaper_background.bind("<Configure>", self._schedule_wallpaper_resize, add="+")
        root.bind("<Configure>", self._schedule_wallpaper_resize, add="+")
        # sidebar
        side = tk.Frame(root, bg=SIDE, width=px(244))
        self.sidebar_frame = side
        side.grid(row=0, column=0, sticky="ns")
        side.pack_propagate(False)
        side.configure(highlightthickness=1, highlightbackground="#20344F")
        brand = tk.Frame(side, bg=SIDE)
        brand.pack(fill="x", padx=18, pady=(25, 25))
        tk.Label(brand, text="◈", bg=SIDE, fg=ACCENT,
                 font=(fam, fs + 17, "bold")).pack(side="left", padx=(0, 10))
        brand_text = tk.Frame(brand, bg=SIDE)
        brand_text.pack(side="left")
        tk.Label(brand_text, text="tune25", bg=SIDE, fg=FG,
                 font=(fam, fs + 18, "bold")).pack(anchor="w")
        tk.Label(brand_text, text="SOUND / IN MOTION", bg=SIDE, fg=ACCENT,
                 font=(fam, max(7, fs - 2), "bold")).pack(anchor="w", pady=(1, 0))
        self._button(side, "+  Add folder", self.add_folder, SIDE, anchor="w"
                     ).pack(fill="x", padx=10, pady=3)
        self._button(side, "+  Add files", self.add_files, SIDE, anchor="w"
                     ).pack(fill="x", padx=10, pady=3)
        self._button(side, "+  Add from link", self.add_link, SIDE, anchor="w"
                     ).pack(fill="x", padx=10, pady=3)
        self._button(side, "♫  Free licensed music", self.open_free_music, SIDE, anchor="w"
                     ).pack(fill="x", padx=10, pady=3)
        tk.Frame(side, bg=FIELD, height=1).pack(fill="x", padx=16, pady=(14, 0))
        tk.Label(side, text="YOUR MUSIC", bg=SIDE, fg=MUTED, font=self.f_small
                 ).pack(anchor="w", padx=20, pady=(18, 8))
        self._button(side, "Delete playlist", self.delete_playlist, SIDE, anchor="w"
                     ).pack(side="bottom", fill="x", padx=8, pady=(0, 8))
        self._button(side, "New playlist", self.new_playlist, SIDE, anchor="w"
                     ).pack(side="bottom", fill="x", padx=8, pady=1)
        self._button(side, "↻  Check for updates", self.check_for_updates, SIDE, anchor="w"
                     ).pack(side="bottom", fill="x", padx=8, pady=1)
        self._button(side, "⚙  Settings", self.open_settings, SIDE, anchor="w"
                     ).pack(side="bottom", fill="x", padx=8, pady=(1, 10))
        self.nav = tk.Listbox(side, bg=SIDE, fg=FG, selectbackground=NAV_SEL,
                              selectforeground=ACCENT, activestyle="none",
                              highlightthickness=0, borderwidth=0,
                              exportselection=False, font=self.f_bold, height=12)
        self.nav.pack(fill="both", expand=True, padx=12, pady=(4, 12))
        self.nav.bind("<<ListboxSelect>>", self._on_nav)
        self.nav.bind("<space>", self._key_space)

        # main area
        main = tk.Frame(root, bg=BG)
        self.main_frame = main
        main.grid(row=0, column=1, sticky="nsew")
        main.grid_rowconfigure(1, weight=1)
        main.grid_columnconfigure(0, weight=1)

        head = tk.Frame(main, bg=BG, height=142)
        head.grid(row=0, column=0, columnspan=2, sticky="ew", padx=20, pady=(14, 12))
        head.grid_propagate(False)
        self.wallpaper_banner = tk.Canvas(head, bg=BG, highlightthickness=0, bd=0)
        self.wallpaper_banner.place(x=0, y=0, relwidth=1, relheight=1)
        self.wallpaper_banner.tk.call("lower", self.wallpaper_banner._w)
        self.wallpaper_banner.bind("<Configure>", self._schedule_wallpaper_resize, add="+")
        titles = tk.Frame(head, bg=BG)
        titles.pack(side="left")
        self.title_var = tk.StringVar()
        self.sub_var = tk.StringVar()
        tk.Label(titles, textvariable=self.title_var, bg=BG, fg=FG,
                 font=(fam, fs + 25, "bold"), anchor="w").pack(anchor="w")
        tk.Label(titles, textvariable=self.sub_var, bg=BG, fg=MUTED,
                 font=(fam, fs, "normal"), anchor="w").pack(anchor="w", pady=(7, 0))
        self.search_var = tk.StringVar()
        self.search = tk.Entry(head, textvariable=self.search_var, bg=FIELD, fg=FG,
                               insertbackground=FG, relief="flat",
                               font=self.f_norm, width=30)
        self.search.pack(side="right", ipady=9, ipadx=8)
        tk.Label(head, text="FIND A TRACK", bg=BG, fg=ACCENT, font=self.f_small
                 ).pack(side="right", padx=10)
        self.search_var.trace_add("write", self._on_search)

        # Library actions sit above the song-list panel, beside the heading.
        actions = tk.Frame(head, bg=BG)
        actions.pack(side="bottom", anchor="w", fill="x", pady=(10, 0))
        self._button(actions, "↶  UNDO", self.undo_deletion, BG,
                     anchor="center").pack(side="left", padx=(0, 8))
        self._button(actions, "DELETE ALL", self.delete_all_songs, BG,
                     anchor="center").pack(side="left")
        self._button(actions, "CLEAN DUPLICATES", self.delete_duplicate_songs, BG,
                     anchor="center").pack(side="right")

        st = ttk.Style(root)
        st.theme_use("clam")
        st.configure("Treeview", background=PANEL, fieldbackground=PANEL,
                     foreground=FG, borderwidth=0, rowheight=px(72), font=self.f_norm, relief="flat",
                     padding=(10, 9))
        st.map("Treeview", background=[("selected", SEL)],
               foreground=[("selected", FG)])
        st.configure("Treeview.Heading", background=FIELD, foreground=ACCENT,
                     relief="flat", borderwidth=0, font=self.f_bold, padding=(14, 14))
        st.map("Treeview.Heading", background=[("active", BG)])
        st.configure("Vertical.TScrollbar", background=FIELD, troughcolor=PANEL,
                     borderwidth=0, arrowcolor=MUTED)

        self.tree = ttk.Treeview(main, columns=("n", "title", "artist", "time", "heart"),
                                 show="tree headings", selectmode="extended")
        self.tree.heading("#0", text="ART / RANK", anchor="w")
        self.tree.column("#0", width=px(82), minwidth=px(82), stretch=False, anchor="center")
        for col, text, width, anchor, stretch in (
            ("n", "#", 44, "e", False),
            ("title", "Title", 340, "w", True),
            ("artist", "Artist", 200, "w", True),
            ("time", "Time", 70, "e", False),
            ("heart", "", 34, "center", False),
        ):
            self.tree.heading(col, text=text, anchor=anchor)
            self.tree.column(col, width=px(width), anchor=anchor, stretch=stretch)
        self.tree.tag_configure("hover", background=HOVER)
        self.tree.tag_configure("playing", foreground=ACCENT, background="#17233D")
        self.tree.tag_configure("heart_hover", foreground="#EED7F4")
        self.tree.tag_configure("heart_liked", foreground="#FF6B9D")
        sb = ttk.Scrollbar(main, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=1, column=0, sticky="nsew", padx=(22, 0), pady=(0, 14))
        sb.grid(row=1, column=1, sticky="ns", pady=(0, 14), padx=(0, 12))
        self.tree.bind("<Motion>", self._on_hover)
        self.tree.bind("<Button-1>", self._on_tree_click, add="+")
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
        tk.Label(main, textvariable=self.status_var, bg=BG, fg=MUTED,
                 font=self.f_small, anchor="w").grid(
            row=2, column=0, columnspan=2, sticky="ew", padx=16, pady=6)

        # Built-in lyrics panel: hidden until the microphone icon is clicked.
        self._lyrics_panel_width = px(340)
        self.lyrics_sash = tk.Frame(root, bg=FIELD, width=px(6), cursor="sb_h_double_arrow")
        self.lyrics_sash.grid_propagate(False)
        self.lyrics_sash.bind("<Button-1>", self._start_lyrics_resize)
        self.lyrics_sash.bind("<B1-Motion>", self._drag_lyrics_resize)
        self.lyrics_sash.bind("<Enter>", lambda e: self.lyrics_sash.configure(bg=ACCENT))
        self.lyrics_sash.bind("<Leave>", lambda e: self.lyrics_sash.configure(bg=FIELD))
        self.lyrics_panel = tk.Frame(root, bg=BG, width=self._lyrics_panel_width,
                                     highlightthickness=1, highlightbackground="#263541")
        self.lyrics_panel.grid_propagate(False)
        self.lyrics_panel.grid_columnconfigure(0, weight=1)
        self.lyrics_panel.grid_rowconfigure(5, weight=1)
        lyric_head = tk.Frame(self.lyrics_panel, bg=BG)
        lyric_head.grid(row=0, column=0, sticky="ew", padx=16, pady=(16, 7))
        tk.Label(lyric_head, text="NOW PLAYING  /  LYRICS", bg=BG, fg=ACCENT,
                 font=self.f_bold).pack(side="left")
        self._lyrics_font_size = 13
        size_controls = tk.Frame(lyric_head, bg=BG)
        size_controls.pack(side="right", padx=(8, 10))
        for label, delta in (("A−", -1), ("A+", 1)):
            control = tk.Label(size_controls, text=label, bg=BG, fg=MUTED,
                               font=self.f_bold, cursor="hand2", padx=5)
            control.pack(side="left")
            control.bind("<Button-1>", lambda e, d=delta: self._change_lyrics_size(d))
            control.bind("<Enter>", lambda e, w=control: w.configure(fg=ACCENT))
            control.bind("<Leave>", lambda e, w=control: w.configure(fg=MUTED))
        self.lyrics_compact_button = tk.Label(
            lyric_head, text="MINI", bg=BG, fg=MUTED,
            font=self.f_bold, cursor="hand2", padx=7)
        self.lyrics_compact_button.pack(side="right")
        self.lyrics_compact_button.bind(
            "<Button-1>", lambda e: self.toggle_lyrics_compact())
        self.lyrics_compact_button.bind(
            "<Enter>", lambda e: self.lyrics_compact_button.configure(fg=ACCENT))
        self.lyrics_compact_button.bind(
            "<Leave>", lambda e: self.lyrics_compact_button.configure(fg=MUTED))
        close_lyrics = tk.Label(lyric_head, text="×", bg=BG, fg=MUTED,
                                font=self.f_title, cursor="hand2")
        close_lyrics.pack(side="right")
        close_lyrics.bind("<Button-1>", lambda e: self.close_lyrics())
        self.lyrics_cover = tk.Canvas(self.lyrics_panel, width=170, height=170,
                                      bg=PANEL, highlightthickness=1,
                                      highlightbackground=FIELD, bd=0)
        self.lyrics_cover.grid(row=1, column=0, padx=12, pady=(2, 8))
        self.lyrics_song = tk.Label(self.lyrics_panel, text="Choose a song",
                                    bg=BG, fg=FG, font=self.f_title,
                                    wraplength=264, justify="center", anchor="center")
        self.lyrics_song.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 1))
        self.lyrics_artist = tk.Label(self.lyrics_panel, text="",
                                      bg=BG, fg=MUTED, font=self.f_norm,
                                      wraplength=264, justify="center", anchor="center")
        self.lyrics_artist.grid(row=3, column=0, sticky="ew", padx=12, pady=(0, 8))
        next_card = tk.Frame(self.lyrics_panel, bg=PANEL, padx=12, pady=8,
                             highlightthickness=1, highlightbackground=FIELD)
        self.lyrics_next_card = next_card
        next_card.grid(row=4, column=0, sticky="ew", padx=12, pady=(0, 8))
        tk.Label(next_card, text="UP NEXT", bg=PANEL, fg=ACCENT,
                 font=self.f_small).pack(anchor="w")
        self.lyrics_next = tk.Label(next_card, text="No queued track",
                                    bg=PANEL, fg=FG, font=self.f_bold,
                                    wraplength=245, justify="left", anchor="w")
        self.lyrics_next.pack(anchor="w", fill="x", pady=(2, 0))
        self.lyrics_next_art = tk.Canvas(next_card, width=68, height=68, bg=FIELD,
                                         highlightthickness=0, bd=0)
        self.lyrics_next_art.pack(side="left", pady=(8, 0))
        self.lyrics_next_mic = tk.Label(next_card, text="🎤", bg=PANEL, fg=ACCENT,
                                        font=("Segoe UI Emoji", 9), cursor="hand2")
        self.lyrics_next_mic.pack(side="right", anchor="se", padx=(8, 0), pady=(8, 0))
        self.lyrics_next_mic.bind("<Button-1>", lambda e: self.open_lyrics(show_up_next=True))
        lyric_body = tk.Frame(self.lyrics_panel, bg=PANEL,
                              highlightthickness=1, highlightbackground="#263541")
        lyric_body.grid(row=5, column=0, sticky="nsew", padx=12, pady=(0, 12))
        self.lyrics_text = tk.Text(lyric_body, wrap="word", bg=PANEL, fg=FG,
                                   insertbackground=FG, relief="flat", borderwidth=0,
                                   padx=12, pady=18,
                                   font=(self.f_norm.actual("family"), self._lyrics_font_size, "bold"),
                                   spacing1=5, spacing3=8, state="disabled")
        lyric_scroll = ttk.Scrollbar(lyric_body, orient="vertical",
                                     command=self.lyrics_text.yview)
        self.lyrics_text.configure(yscrollcommand=lyric_scroll.set)
        lyric_scroll.pack(side="right", fill="y")
        self.lyrics_text.pack(side="left", fill="both", expand=True)
        self.lyrics_text.tag_configure("current", foreground="#FFFFFF", background="#164B49", font=(self.f_norm.actual("family"), self._lyrics_font_size, "bold"), spacing1=7, spacing3=9)
        self.lyrics_text.tag_configure("normal", foreground=FG, justify="center", spacing1=6, spacing3=8)
        self.lyrics_text.tag_configure("muted", foreground=MUTED, justify="center", spacing1=6, spacing3=8)
        self.lyrics_sash.grid_remove()
        self.lyrics_panel.grid_remove()
        self._lyrics_path = None
        self._lyrics_lines = []
        self._lyrics_job = None
        self._lyrics_last = -1
        self._lyrics_request = 0
        self._lyrics_compact = False
        self._lyrics_normal_geometry = None

        # bottom player bar
        bar = tk.Frame(root, bg=BAR, height=px(118), highlightthickness=1, highlightbackground="#263A50")
        self.player_bar = bar
        bar.grid(row=1, column=0, columnspan=3, sticky="ew")
        bar.grid_propagate(False)
        bar.grid_columnconfigure(1, weight=1)
        bar.grid_rowconfigure(0, weight=1)

        left = tk.Frame(bar, bg=BAR, width=px(350))
        left.grid(row=0, column=0, sticky="nsw", padx=16)
        left.pack_propagate(False)
        self.art_size = px(82)
        self.art = tk.Canvas(left, width=self.art_size, height=self.art_size, bg=BAR,
                             highlightthickness=0)
        self.art.pack(side="left")
        inner = tk.Frame(left, bg=BAR)
        inner.pack(side="left", padx=(12, 0))
        title_row = tk.Frame(inner, bg=BAR)
        title_row.pack(anchor="w")
        self.np_title = tk.Label(title_row, text="Nothing playing", bg=BAR, fg=FG,
                                 font=self.f_bold, anchor="w")
        self.np_title.pack(side="left")
        self.b_lyrics = tk.Label(title_row, text="🎤", bg=BAR, fg=MUTED,
                                 font=("Segoe UI Emoji", 8), cursor="hand2", padx=2)
        self.b_lyrics.pack(side="left")
        self.b_lyrics.bind("<Button-1>", lambda e: self.open_lyrics())
        self.b_lyrics.bind("<Enter>", lambda e: self.b_lyrics.configure(fg=ACCENT))
        self.b_lyrics.bind("<Leave>", lambda e: self.b_lyrics.configure(fg=MUTED))
        self.np_artist = tk.Label(inner, text="", bg=BAR, fg=MUTED,
                                  font=self.f_small, anchor="w")
        self.np_artist.pack(anchor="w")
        self._set_art("", None)
        self._refresh_queue_preview()

        mid = tk.Frame(bar, bg=BAR)
        mid.grid(row=0, column=1, sticky="ew", padx=10)
        row = tk.Frame(mid, bg=BAR)
        row.pack(pady=(12, 5))
        self.b_shuffle = self._button(row, "⇄  SHUFFLE", self.toggle_shuffle, BAR, width=11)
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

        right = tk.Frame(bar, bg=BAR, width=px(250))
        right.grid(row=0, column=2, sticky="nsew", padx=(8, 16))
        right.grid_columnconfigure(1, weight=1)
        right.pack_propagate(False)
        tk.Label(right, text="◖", bg=BAR, fg=ACCENT,
                 font=(fam, fs + 8, "bold")).pack(side="left", padx=(0, 8))
        self.vol = Bar(right, px(28), on_drag=self._vol_drag,
                       on_commit=self._vol_commit)
        self.vol.c.configure(width=px(150), height=px(28))
        self.vol.c.pack(side="left", fill="x", expand=True, padx=(0, 8), pady=(0, 0))
        self.vol_value = tk.Label(right, text="80%", bg=BAR, fg=FG, font=self.f_small, width=4)
        self.vol_value.pack(side="left")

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
        self.b_shuffle.configure(
            text="⇄  SHUFFLE ON" if self.core.shuffle else "⇄  SHUFFLE",
            fg=ACCENT if self.core.shuffle else FG)
        names = {"off": "Repeat", "all": "Repeat all", "one": "Repeat 1"}
        self.b_repeat.configure(text=names[self.core.repeat],
                                fg=FG if self.core.repeat == "off" else ACCENT)
        self.b_play.set_kind("pause" if (self.loaded and not self.paused) else "play")

    def _refresh_nav(self):
        if self.view is not None and (
                self.view not in self.core.playlists
                or (self.view == self.liked_playlist
                    and not self.core.playlists.get(self.liked_playlist))):
            self.view = None
        self.nav.delete(0, "end")
        self.nav.insert("end", "  Library")
        self.nav_names = [n for n, tracks in self.core.playlists.items()
                          if n != self.liked_playlist or bool(tracks)]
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
            liked = p in self.core.playlists.get(self.liked_playlist, [])
            heart = "♥" if liked else ("♡" if str(i) == self._hover else "")
            title_text = m["title"]
            streams = self._song_stream_count(m)
            # Clean album artwork; show the #1 marker beside the song title instead.
            rarity = self._song_rarity(streams)
            rarity_label = {"LEGENDARY": "LEGENDARY", "EPIC": "EPIC",
                            "RARE": "RARE", "COOL": "COOL",
                            "COMMON": "COMMON"}.get(rarity, "")
            # Use plain text rather than emoji: Windows Treeview fonts can omit
            # emoji glyphs, making the whole #1 marker appear to be missing.
            badge = ("   [#1  " + rarity_label + "]") if streams is not None else ""
            cover = self._cover_photo(p, self._px(54))
            if cover is None:
                cover = self._generated_cover(title_text, self._px(54))
            display_title = title_text + badge
            self.tree.insert("", "end", iid=str(i), image=cover,
                             values=(i + 1, display_title, m["artist"], t, heart),
                             tags=("playing",) if p == cur else ())
            if not hasattr(self, "_library_cover_refs"):
                self._library_cover_refs = {}
            self._library_cover_refs[str(i)] = cover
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
        if 0 <= i < len(self.view_paths) and self.view_paths[i] in self.core.playlists.get(self.liked_playlist, []):
            tags.append("heart_liked")
        elif iid == self._hover:
            tags.append("heart_hover")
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
                i = int(x)
                if 0 <= i < len(self.view_paths):
                    p = self.view_paths[i]
                    liked = p in self.core.playlists.get(self.liked_playlist, [])
                    vals = list(self.tree.item(x, "values"))
                    vals[4] = "♥" if liked else ("♡" if x == iid else "")
                    self.tree.item(x, values=vals, tags=self._tags_for(x))

    def _on_tree_click(self, event):
        row = self.tree.identify_row(event.y)
        col = self.tree.identify_column(event.x)
        if row and col == "#5":
            idx = int(row)
            if 0 <= idx < len(self.view_paths):
                self._toggle_like(self.view_paths[idx])
                return "break"

    def _toggle_like(self, path):
        liked = self.core.playlists.setdefault(self.liked_playlist, [])
        if path in liked:
            liked.remove(path)
            self.status("Removed from My liked songs")
        else:
            if path in self.core.meta and path not in liked:
                liked.append(path)
            self.status("Added to My liked songs")
        self.core.save()
        self._refresh_nav()
        self._refresh_list()

    @staticmethod
    def _stream_key(value):
        value = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
        value = value.casefold().replace("&", " and ")
        return re.sub(r"[^a-z0-9]+", " ", value).strip()

    def _song_stream_count(self, meta):
        """Look up lifetime Spotify streams by normalized title AND artist."""
        title = self._stream_key(meta.get("title", ""))
        artist = self._stream_key(meta.get("artist", ""))
        if not title or not artist:
            return None
        exact = self._kworb_streams.get((title, artist))
        if exact is not None:
            return exact
        # Local tags often include featured artists or multiple credited names,
        # while Kworb's all-time list may store only the primary artist.
        candidates = []
        for credited in re.split(r";|,|\s+feat(?:uring)?\.?\s+|\s+ft\.?\s+|\s*&\s*", artist):
            credited = credited.strip()
            if credited:
                value = self._kworb_streams.get((title, credited))
                if value is not None:
                    candidates.append(value)
        if candidates:
            return max(candidates)
        # Match a primary-artist prefix only when the song title is an exact match.
        for (known_title, known_artist), value in self._kworb_streams.items():
            if known_title == title and (
                artist.startswith(known_artist + " ") or
                known_artist.startswith(artist + " ")
            ):
                return value
        return None

    def _load_kworb_cache(self):
        try:
            cache_path = os.path.join(os.path.dirname(DATA_FILE), "kworb_streams.json")
            with open(cache_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if isinstance(payload, dict):
                self._kworb_streams = {
                    tuple(k.split("|", 1)): int(v)
                    for k, v in payload.get("tracks", {}).items()
                    if "|" in k and str(v).isdigit()
                }
                self._kworb_loaded = bool(self._kworb_streams)
                if self._kworb_loaded:
                    self._refresh_list()
        except Exception:
            pass

    def _start_kworb_sync(self):
        if self._kworb_refreshing:
            return
        self._kworb_refreshing = True
        def worker():
            try:
                request = urllib.request.Request(
                    "https://kworb.net/spotify/songs.html",
                    headers={"User-Agent": "tune25/1.3.9 (music library stream lookup)",
                             "Cache-Control": "no-cache"})
                with urllib.request.urlopen(request, timeout=35) as response:
                    page = response.read().decode("utf-8", "replace")
                tracks = {}
                for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", page, re.I | re.S):
                    cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.I | re.S)
                    if len(cells) < 2:
                        continue
                    def clean(raw):
                        return html.unescape(re.sub(r"<[^>]+>", " ", raw)).replace("\xa0", " ").strip()
                    artist_title = re.sub(r"\s+", " ", clean(cells[0]))
                    stream_text = re.sub(r"[^0-9]", "", clean(cells[1]))
                    if " - " not in artist_title or not stream_text:
                        continue
                    artist, title = artist_title.split(" - ", 1)
                    key = (self._stream_key(title), self._stream_key(artist))
                    if all(key):
                        tracks[key] = int(stream_text)
                if not tracks:
                    raise ValueError("Kworb returned no readable track rows")
                self._kworb_q.put(("ok", tracks))
            except Exception as exc:
                self._kworb_q.put(("error", str(exc)))
        threading.Thread(target=worker, name="tune25-kworb", daemon=True).start()

    def _poll_kworb(self):
        try:
            while True:
                status, payload = self._kworb_q.get_nowait()
                self._kworb_refreshing = False
                if status == "ok":
                    self._kworb_streams = payload
                    self._kworb_loaded = True
                    try:
                        cache_path = os.path.join(os.path.dirname(DATA_FILE), "kworb_streams.json")
                        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
                        temp = cache_path + ".tmp"
                        with open(temp, "w", encoding="utf-8") as f:
                            json.dump({"updated": int(time.time()),
                                       "tracks": {t + "|" + a: n for (t, a), n in payload.items()}},
                                      f, ensure_ascii=False)
                        os.replace(temp, cache_path)
                    except Exception:
                        pass
                    self._refresh_list()
                    self.status("Kworb Spotify stream totals updated · %d tracks indexed" % len(payload), 9000)
                else:
                    self.status("Couldn't refresh Kworb stream data; using saved results. " + shorten(payload, 90), 9000)
        except queue.Empty:
            pass
        finally:
            try:
                if self.root.winfo_exists():
                    self.root.after(1000, self._poll_kworb)
            except Exception:
                pass

    @staticmethod
    def _song_rarity(streams):
        if streams is None:
            return "UNRANKED"
        if streams >= 10_000_000:
            return "LEGENDARY"
        if streams >= 1_000_000:
            return "EPIC"
        if streams >= 100_000:
            return "RARE"
        if streams >= 10_000:
            return "COOL"
        return "COMMON"

    def _song_badges(self, meta):
        streams = self._song_stream_count(meta)
        return (["#1", self._song_rarity(streams)] if streams is not None else [])

    def _has_number_one_badge(self, meta):
        return self._song_stream_count(meta) is not None

    def _cover_photo(self, path, size):
        if not path or not os.path.isfile(path):
            return None
        try:
            stamp = os.path.getmtime(path)
            key = (path, int(size), stamp)
            if key in self._album_photo_cache:
                return self._album_photo_cache[key]
            from PIL import Image, ImageTk, ImageOps
            raw = embedded_cover_bytes(path)
            if not raw:
                return None
            image = Image.open(io.BytesIO(raw)).convert("RGB")
            resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
            image = ImageOps.fit(image, (int(size), int(size)), method=resampling)
            photo = ImageTk.PhotoImage(image)
            if len(self._album_photo_cache) >= 8:
                self._album_photo_cache.pop(next(iter(self._album_photo_cache)))
            self._album_photo_cache[key] = photo
            return photo
        except Exception:
            return None

    def _paint_cover(self, canvas, title, path, size):
        canvas.delete("all")
        photo = self._cover_photo(path, size)
        if photo is not None:
            canvas.create_image(size // 2, size // 2, image=photo)
            canvas._cover_photo_ref = photo
        else:
            canvas._cover_photo_ref = None
            canvas.create_rectangle(0, 0, size, size,
                                    fill=art_color(title) if title else FIELD, width=0)
            if title:
                canvas.create_text(size // 2, size // 2, text=title[:1].upper(),
                                   fill=FG, font=self.f_title)

    def _generated_cover(self, title, size):
        """Create a consistent fallback sleeve when a file has no embedded artwork."""
        try:
            from PIL import Image, ImageDraw, ImageFont, ImageTk
            base = art_color(title or "tune25")
            image = Image.new("RGB", (size, size), base)
            draw = ImageDraw.Draw(image)
            draw.rectangle((2, 2, size - 3, size - 3), outline="#FFFFFF", width=max(1, size // 45))
            letter = (title or "♫")[:1].upper()
            try:
                font = ImageFont.truetype("segoeui.ttf", max(12, size // 2))
            except Exception:
                font = ImageFont.load_default()
            box = draw.textbbox((0, 0), letter, font=font)
            draw.text(((size - (box[2] - box[0])) // 2, (size - (box[3] - box[1])) // 2),
                      letter, fill="#FFFFFF", font=font)
            return ImageTk.PhotoImage(image)
        except Exception:
            return None

    def _library_badge_photo(self, path, title, size, rarity):
        """Create album art with a genuinely coloured, rounded #1 badge."""
        try:
            from PIL import Image, ImageDraw, ImageFont, ImageTk, ImageOps
            raw = embedded_cover_bytes(path) if path and os.path.isfile(path) else None
            if raw:
                base = Image.open(io.BytesIO(raw)).convert("RGB")
            else:
                base = Image.new("RGB", (size, size), art_color(title or "tune25"))
                d = ImageDraw.Draw(base)
                d.ellipse((size * .18, size * .18, size * .82, size * .82), fill="#FFFFFF")
            resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
            base = ImageOps.fit(base, (size, size), method=resampling)
            badge_h = self._px(18)
            image = Image.new("RGB", (size, size + badge_h), BG)
            image.paste(base, (0, 0))
            draw = ImageDraw.Draw(image)
            colors = {
                "COMMON": "#35D39A", "COOL": "#45B8FF", "RARE": "#FF78B7",
                "EPIC": "#B18CFF", "LEGENDARY": "#FFC857",
            }
            color = colors.get(rarity, "#35D39A")
            pad = max(2, self._px(3))
            top = size + self._px(2)
            draw.rounded_rectangle((pad, top, size - pad, size + badge_h - 1),
                                   radius=max(3, self._px(5)), fill=color)
            try:
                font = ImageFont.truetype("segoeuib.ttf", max(8, self._px(9)))
            except Exception:
                font = ImageFont.load_default()
            label = "#1"
            box = draw.textbbox((0, 0), label, font=font)
            draw.text(((size - (box[2] - box[0])) / 2,
                       top + (badge_h - (box[3] - box[1])) / 2 - box[1]),
                      label, fill="#111426", font=font)
            return ImageTk.PhotoImage(image)
        except Exception:
            return None

    def _set_art(self, title, path=None):
        self._paint_cover(self.art, title, path, self.art_size)

    def _set_lyrics_cover(self, path, title):
        self._paint_cover(self.lyrics_cover, title, path, 156)

    def _refresh_queue_preview(self):
        if not hasattr(self, "lyrics_next"):
            return
        upcoming = self.core.up_next()
        if not upcoming:
            self.lyrics_next.configure(text="Queue finished")
            self.lyrics_next_art.delete("all")
            self.lyrics_next_art.create_text(34, 34, text="♫", fill=MUTED,
                                             font=("Segoe UI", 22, "bold"))
        else:
            info = self.core.info(upcoming)
            artist = info.get("artist") or "Unknown artist"
            self.lyrics_next.configure(text="%s\n%s" % (info.get("title", "Untitled"), artist))
            self._paint_cover(self.lyrics_next_art, info.get("title", ""), upcoming, 68)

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
                    "The files on your computer are NOT deleted.\n\n"
                    "You can use Undo last deletion to restore them." % len(paths)):
                return
            self.core.remove_from_library(paths)
        else:
            # Playlist-only removals are also undoable without deleting library songs.
            snapshot = {
                "library": list(self.core.library),
                "meta": {p: dict(m) for p, m in self.core.meta.items()},
                "playlists": {n: list(items) for n, items in self.core.playlists.items()},
            }
            self.core._undo_state = snapshot
            self.core.remove_from_playlist(self.view, paths)
        self._refresh_list()
        self.status("Removed. Use “Undo last deletion” to restore.")

    def delete_all_songs(self):
        if self.view is not None:
            self.status("Open Library first to delete all songs.")
            return
        count = len(self.core.library)
        if not count:
            self.status("Your library is already empty.")
            return
        if not self.mb.askyesno(
                APP_NAME,
                "Delete ALL %d songs from your tune25 library?\n\n"
                "This also clears playlist entries, but does NOT delete audio "
                "files from your computer. You can undo this once." % count):
            return
        self.core.delete_all_library()
        self._refresh_nav()
        self._refresh_list()
        self.status("Deleted all %d songs. Use “Undo last deletion” to restore them." % count, 10000)

    def undo_deletion(self):
        if not self.core.undo_last_removal():
            self.status("Nothing to undo.")
            return
        self._refresh_nav()
        self._refresh_list()
        self.status("Last deletion undone. Your songs and playlists are restored.", 8000)

    def delete_duplicate_songs(self):
        if self.view is not None:
            self.status("Open Library first to delete duplicate songs.")
            return
        # Match normalized title + artist metadata; preserve the first library copy.
        seen = set()
        duplicates = []
        for path in self.core.library:
            info = self.core.info(path)
            title = " ".join(str(info.get("title", "")).casefold().split())
            artist = " ".join(str(info.get("artist", "")).casefold().split())
            if not title:
                title = os.path.splitext(os.path.basename(path))[0].casefold().strip()
            key = (title, artist)
            if key in seen:
                duplicates.append(path)
            else:
                seen.add(key)
        if not duplicates:
            self.status("No duplicate songs found.")
            return
        if not self.mb.askyesno(
                APP_NAME,
                "Delete %d duplicate song entr%s from your library?\n\n"
                "One copy of each matching title and artist will be kept. "
                "Audio files on your computer will NOT be deleted. "
                "You can undo this once." %
                (len(duplicates), "y" if len(duplicates) == 1 else "ies")):
            return
        self.core.remove_from_library(duplicates)
        self._refresh_nav()
        self._refresh_list()
        self.status("Removed %d duplicate entr%s. Use Undo last deletion to restore." %
                    (len(duplicates), "y" if len(duplicates) == 1 else "ies"), 10000)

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

    def open_free_music(self):
        """Browse Internet Archive audio records carrying a Creative Commons licence."""
        tk = self.tk
        win = tk.Toplevel(self.root)
        win.title("tune25  /  Free licensed music")
        win.configure(bg=BG)
        win.geometry("850x570")
        win.minsize(680, 460)
        win.transient(self.root)
        win.grab_set()
        tk.Label(win, text="FREE & OPEN MUSIC", bg=BG, fg=ACCENT,
                 font=("Segoe UI", 22, "bold")).pack(anchor="w", padx=24, pady=(22, 2))
        tk.Label(win, text="Search Internet Archive audio with a visible Creative Commons licence.",
                 bg=BG, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w", padx=25, pady=(0, 14))
        search_row = tk.Frame(win, bg=BG)
        search_row.pack(fill="x", padx=24, pady=(0, 12))
        query_v = tk.StringVar()
        search_entry = tk.Entry(search_row, textvariable=query_v, bg=FIELD, fg=FG,
                                insertbackground=FG, relief="flat",
                                font=("Segoe UI", 10))
        search_entry.pack(side="left", fill="x", expand=True, ipady=10, padx=(0, 8))
        status_v = tk.StringVar(value="Search tracks, artists or styles.")
        tk.Label(win, textvariable=status_v, bg=BG, fg=MUTED,
                 font=("Segoe UI", 8), anchor="w").pack(fill="x", padx=25, pady=(0, 7))
        table_frame = tk.Frame(win, bg=PANEL)
        table_frame.pack(fill="both", expand=True, padx=24, pady=(0, 12))
        columns = ("title", "artist", "licence")
        table = self.ttk.Treeview(table_frame, columns=columns, show="headings",
                                  selectmode="browse")
        table.heading("title", text="TRACK")
        table.heading("artist", text="ARTIST / CREATOR")
        table.heading("licence", text="LICENCE")
        table.column("title", width=300, minwidth=160)
        table.column("artist", width=190, minwidth=110)
        table.column("licence", width=220, minwidth=130)
        scroll = self.ttk.Scrollbar(table_frame, orient="vertical", command=table.yview)
        table.configure(yscrollcommand=scroll.set)
        table.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        bottom = tk.Frame(win, bg=BG)
        bottom.pack(fill="x", padx=24, pady=(0, 20))
        state = {"items": [], "page": 1, "total": 0}

        def render(items, message):
            if not win.winfo_exists():
                return
            state["items"] = items
            table.delete(*table.get_children())
            for i, item in enumerate(items):
                licence = item.get("licenseurl", "")
                slug = os.path.basename(urllib.parse.urlparse(licence).path.rstrip("/")) or "CC"
                table.insert("", "end", iid=str(i),
                             values=(item.get("title") or "Untitled",
                                     item.get("creator") or "Unknown",
                                     slug.upper()))
            status_v.set(message)

        def do_search(_event=None):
            query = query_v.get().strip()
            status_v.set("Searching the licensed catalogue…")
            table.delete(*table.get_children())
            def worker():
                try:
                    q = "mediatype:audio AND licenseurl:creativecommons.org"
                    if query:
                        safe = query.replace("\\", " ").replace('"', " ").strip()
                        q += ' AND (title:"%s" OR creator:"%s")' % (safe, safe)
                    params = [
                        ("q", q), ("rows", "100"), ("page", str(state["page"])), ("output", "json"),
                        ("sort[]", "downloads desc"),
                        ("fl[]", "identifier"), ("fl[]", "title"),
                        ("fl[]", "creator"), ("fl[]", "licenseurl"),
                    ]
                    url = "https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(params)
                    req = urllib.request.Request(url, headers={"User-Agent": "tune25/1.2.2"})
                    with urllib.request.urlopen(req, timeout=20) as response:
                        data = json.loads(response.read().decode("utf-8", errors="replace"))
                    response_data = data.get("response", {})
                    docs = response_data.get("docs", [])
                    total = int(response_data.get("numFound", 0) or 0)
                    items = []
                    for item in docs:
                        licence = str(item.get("licenseurl") or "")
                        host = (urllib.parse.urlparse(licence).hostname or "").lower()
                        path = urllib.parse.urlparse(licence).path.lower()
                        if host not in ("creativecommons.org", "www.creativecommons.org"):
                            continue
                        if not (path.startswith("/licenses/") or path.startswith("/publicdomain/zero/")
                                or path.startswith("/publicdomain/mark/")):
                            continue
                        items.append(item)
                    message = "%d tracks shown • %d catalogue results • page %d. Check each licence before reuse." % (len(items), total, state["page"])
                    self.root.after(0, lambda: (state.update({"total": total}), render(items, message), page_label.configure(text="PAGE %d" % state["page"])))
                except Exception as exc:
                    message = "Search failed: %s" % shorten(exc, 150)
                    self.root.after(0, lambda msg=message: render([], msg))
            threading.Thread(target=worker, daemon=True).start()

        def open_licence():
            selected = table.selection()
            if not selected:
                return
            item = state["items"][int(selected[0])]
            link = item.get("licenseurl", "")
            if link:
                webbrowser.open(link)

        def download_selected():
            selected = table.selection()
            if not selected:
                status_v.set("Choose a track first.")
                return
            item = state["items"][int(selected[0])]
            identifier = item.get("identifier")
            licence = item.get("licenseurl", "")
            status_v.set("Checking item files and licence…")
            def worker():
                try:
                    if not identifier:
                        raise DownloadError("The catalogue record has no item identifier.")
                    details = _http_json("https://archive.org/metadata/" + urllib.parse.quote(identifier, safe=""))
                    files = details.get("files", [])
                    candidates = []
                    for entry in files:
                        name = str(entry.get("name", ""))
                        ext = os.path.splitext(name)[1].lower()
                        if ext in AUDIO_EXT and not entry.get("private"):
                            candidates.append(entry)
                    if not candidates:
                        raise DownloadError("This record has no downloadable MP3, OGG, WAV or FLAC file.")
                    def file_rank(entry):
                        try:
                            file_size = int(entry.get("size") or 0)
                        except (TypeError, ValueError):
                            file_size = 0
                        return (
                            entry.get("source") != "original",
                            os.path.splitext(str(entry.get("name", "")))[1].lower() != ".mp3",
                            file_size > MAX_DOWNLOAD,
                        )
                    candidates.sort(key=file_rank)
                    filename = str(candidates[0]["name"])
                    url = "https://archive.org/download/%s/%s" % (
                        urllib.parse.quote(identifier, safe=""),
                        urllib.parse.quote(filename, safe=""))
                    path = download_audio(url, DOWNLOAD_DIR)
                    def completed():
                        if not win.winfo_exists():
                            return
                        self._add([path])
                        if path in self.core.meta:
                            self.core.meta[path]["licenseurl"] = licence
                            self.core.meta[path]["source_url"] = "https://archive.org/details/" + identifier
                            self.core.save()
                        self.status("Added Creative Commons music: %s" % os.path.basename(path), 7000)
                        status_v.set("Added to your tune25 library. Licence/source details are saved with this track; check attribution terms.")
                    self.root.after(0, completed)
                except Exception as exc:
                    message = "Download failed: %s" % shorten(exc, 150)
                    self.root.after(0, lambda msg=message: status_v.set(msg))
            threading.Thread(target=worker, daemon=True).start()

        tk.Button(search_row, text="SEARCH", command=do_search, bg=ACCENT, fg="#071014",
                  activebackground=ACCENT, relief="flat", bd=0, padx=18, pady=9,
                  cursor="hand2", font=("Segoe UI", 9, "bold")).pack(side="right")
        tk.Button(bottom, text="OPEN LICENCE", command=open_licence, bg=FIELD, fg=FG,
                  activebackground=SEL, relief="flat", bd=0, padx=14, pady=10,
                  cursor="hand2", font=("Segoe UI", 9, "bold")).pack(side="left")
        tk.Button(bottom, text="DOWNLOAD TO MY LIBRARY  ↓", command=download_selected,
                  bg=ACCENT, fg="#071014", activebackground=ACCENT,
                  relief="flat", bd=0, padx=18, pady=10,
                  cursor="hand2", font=("Segoe UI", 9, "bold")).pack(side="right")
        page_controls = tk.Frame(bottom, bg=BG)
        page_controls.pack(side="left", padx=(12, 0))
        page_label = tk.Label(page_controls, text="PAGE 1", bg=BG, fg=MUTED,
                              font=("Segoe UI", 8, "bold"))
        page_label.pack(side="left", padx=8)
        def change_page(delta):
            maximum = max(1, (state["total"] + 99) // 100)
            state["page"] = max(1, min(maximum, state["page"] + delta))
            do_search()
        tk.Button(page_controls, text="← PREVIOUS", command=lambda: change_page(-1),
                  bg=FIELD, fg=FG, relief="flat", bd=0, padx=9, pady=8).pack(side="left")
        tk.Button(page_controls, text="NEXT →", command=lambda: change_page(1),
                  bg=FIELD, fg=FG, relief="flat", bd=0, padx=9, pady=8).pack(side="left", padx=(5, 0))
        search_entry.bind("<Return>", lambda _e: (state.update({"page": 1}), do_search()))
        do_search()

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

    # ---- lyrics --------------------------------------------------------------
    def _change_lyrics_size(self, delta):
        """Let listeners resize the lyrics text without reopening the panel."""
        self._lyrics_font_size = max(8, min(28, self._lyrics_font_size + delta))
        self.lyrics_text.configure(
            font=(self.f_norm.actual("family"), self._lyrics_font_size, "bold"))

    def _start_lyrics_resize(self, event):
        self._lyrics_resize_start = event.x_root
        self._lyrics_resize_width = self._lyrics_panel_width

    def _drag_lyrics_resize(self, event):
        # Dragging the divider left widens the lyrics panel; right narrows it.
        delta = self._lyrics_resize_start - event.x_root
        minimum = self._px(210)
        maximum = min(self._px(620), int(self.root.winfo_width() * 0.55))
        self._lyrics_panel_width = max(minimum, min(maximum, self._lyrics_resize_width + delta))
        self.lyrics_panel.configure(width=self._lyrics_panel_width)
        self.root.update_idletasks()

    def _poll_lyrics(self):
        """Run lyric UI updates on Tk's main thread, never from the network worker."""
        try:
            while True:
                callback = self._lyrics_q.get_nowait()
                try:
                    callback()
                except Exception as exc:
                    self.status("Lyrics display error: %s" % shorten(exc, 70), 7000)
        except queue.Empty:
            pass
        except Exception as exc:
            try:
                self.status("Lyrics update error: %s" % shorten(exc, 70), 7000)
            except Exception:
                pass
        finally:
            try:
                if self.root.winfo_exists():
                    self.root.after(100, self._poll_lyrics)
            except Exception:
                pass

    def toggle_lyrics_compact(self):
        """Toggle a small, lyrics-only window without interrupting playback."""
        if not getattr(self, "_lyrics_compact", False):
            if not self.lyrics_panel.winfo_ismapped():
                self.open_lyrics()
                if not self.lyrics_panel.winfo_ismapped():
                    return
            self._lyrics_normal_geometry = self.root.geometry()
            self._lyrics_compact = True
            for widget in (self.sidebar_frame, self.main_frame, self.player_bar,
                           self.lyrics_sash):
                widget.grid_remove()
            for column in range(4):
                self.root.grid_columnconfigure(column, weight=0, minsize=0)
            self.root.grid_columnconfigure(0, weight=1)
            self.root.grid_rowconfigure(0, weight=1)
            self.root.grid_rowconfigure(1, weight=0, minsize=0)
            self.lyrics_panel.configure(width=self._px(460))
            self.lyrics_panel.grid(row=0, column=0, columnspan=4, sticky="nsew")
            self.lyrics_panel.tkraise()
            self.root.minsize(self._px(300), self._px(320))
            self.root.geometry("%dx%d" % (self._px(460), self._px(680)))
            self.lyrics_compact_button.configure(text="FULL")
            self.root.update_idletasks()
        else:
            self._lyrics_compact = False
            self.lyrics_panel.grid_remove()
            self.sidebar_frame.grid(row=0, column=0, sticky="ns")
            self.main_frame.grid(row=0, column=1, sticky="nsew")
            self.player_bar.grid(row=1, column=0, columnspan=3, sticky="ew")
            self.root.grid_columnconfigure(0, weight=0)
            self.root.grid_columnconfigure(1, weight=1)
            self.root.grid_columnconfigure(2, weight=0)
            self.root.grid_columnconfigure(3, weight=0)
            self.root.grid_rowconfigure(0, weight=1)
            self.root.grid_rowconfigure(1, weight=0)
            self.root.minsize(self._px(1120), self._px(700))
            if self._lyrics_normal_geometry:
                self.root.geometry(self._lyrics_normal_geometry)
            self.lyrics_sash.grid(row=0, column=2, sticky="ns")
            self.lyrics_panel.configure(width=self._lyrics_panel_width)
            self.lyrics_panel.grid(row=0, column=3, sticky="nsew")
            self.lyrics_panel.tkraise()
            self.lyrics_compact_button.configure(text="MINI")
            self.root.update_idletasks()

    def close_lyrics(self):
        if getattr(self, "_lyrics_compact", False):
            self.toggle_lyrics_compact()
        self._lyrics_request += 1
        if self._lyrics_job:
            try:
                self.root.after_cancel(self._lyrics_job)
            except Exception:
                pass
            self._lyrics_job = None
        self.lyrics_panel.grid_remove()
        self.lyrics_sash.grid_remove()
        self._lyrics_job = None

    def open_showcase(self):
        """Show album artwork and the next track, leaving the lyrics area blank."""
        path = self.core.current() if self.loaded else None
        if not path:
            return
        self.lyrics_sash.grid(row=0, column=2, sticky="ns")
        self.lyrics_panel.configure(width=self._lyrics_panel_width)
        self.lyrics_panel.grid(row=0, column=3, sticky="nsew")
        self.lyrics_panel.tkraise()
        self.root.update_idletasks()
        info = self.core.info(path)
        title, artist = info.get("title", ""), info.get("artist", "")
        self.lyrics_song.configure(text=title or os.path.basename(path))
        self.lyrics_artist.configure(text=artist or "Unknown artist")
        self._set_lyrics_cover(path, title)
        self._refresh_queue_preview()
        self.lyrics_cover.grid()
        self.lyrics_song.grid()
        self.lyrics_artist.grid()
        self.lyrics_next_card.grid()
        self.lyrics_text.configure(state="normal")
        self.lyrics_text.delete("1.0", "end")
        self.lyrics_text.configure(state="disabled")
        self._lyrics_path = path

    def open_lyrics(self, show_up_next=False):
        """Show lyrics in the right panel, optionally keeping the up-next card visible."""
        path = self.core.current() if self.loaded else None
        if not path:
            selected = self._selected_paths()
            if selected:
                path = selected[0]
        if not path:
            self.status("Play or select a song first to view its lyrics.")
            return
        self.lyrics_sash.grid(row=0, column=2, sticky="ns")
        self.lyrics_panel.configure(width=self._lyrics_panel_width)
        self.lyrics_panel.grid(row=0, column=3, sticky="nsew")
        self.lyrics_panel.tkraise()
        self.root.update_idletasks()
        self._lyrics_path = path
        self._lyrics_lines = []
        self._lyrics_last = -1
        self._lyrics_request += 1
        request_id = self._lyrics_request
        info = self.core.info(path)
        title, artist = info.get("title", ""), info.get("artist", "")
        self.lyrics_song.configure(text=title or os.path.basename(path))
        self.lyrics_artist.configure(text=artist or "Unknown artist")
        self._set_lyrics_cover(path, title)
        if show_up_next:
            self.lyrics_cover.grid()
            self.lyrics_song.grid()
            self.lyrics_artist.grid()
            self.lyrics_next_card.grid()
        else:
            # Hide artwork and queue rows in lyrics-only mode so the text
            # receives the available panel height.
            self.lyrics_cover.grid_remove()
            self.lyrics_song.grid_remove()
            self.lyrics_artist.grid_remove()
            self.lyrics_next_card.grid_remove()
        self._refresh_queue_preview()
        # lyrics_text is already packed inside lyric_body; never switch it to grid().
        text = self.lyrics_text
        text.configure(state="normal")
        text.delete("1.0", "end")
        text.insert("1.0", "Looking for lyrics…", "muted")
        text.configure(state="disabled")
        text.see("1.0")

        def show_result(result):
            if request_id != self._lyrics_request or self._lyrics_path != path:
                return
            plain, synced, source = result
            timed = parse_lrc(synced) if synced else []
            display = timed if timed else [(None, line) for line in plain.splitlines()]
            if not display:
                display = [(None, "No lyrics were provided by the source.")]
            self._lyrics_lines = display
            text.configure(state="normal")
            text.delete("1.0", "end")
            for line_index, (stamp, line) in enumerate(display, start=1):
                text.insert("end", (line or "♪") + "\n", ("normal",))
                # Synced LRC lines are clickable: selecting one seeks playback
                # directly to that line's timestamp. Plain lyrics have no timing
                # metadata, so they remain readable but cannot be seek targets.
                if stamp is not None:
                    tag = "lyric_seek_%d" % line_index
                    text.tag_add(tag, "%d.0" % line_index, "%d.end" % line_index)
                    text.tag_configure(tag, underline=False)
                    text.tag_bind(
                        tag, "<Button-1>",
                        lambda event, target=stamp, lyric_path=path:
                            self._seek_from_lyrics(lyric_path, target))
                    text.tag_bind(
                        tag, "<Enter>",
                        lambda _event: text.configure(cursor="hand2"))
                    text.tag_bind(
                        tag, "<Leave>",
                        lambda _event: text.configure(cursor=""))
            text.insert("end", "\nLyrics source: %s" % source, ("muted",))
            if timed:
                text.insert("end", "\nClick any lyric line to jump to that moment.", ("muted",))
            else:
                text.insert("end", "\nThese lyrics are not time-synced, so line seeking is unavailable.", ("muted",))
            text.configure(state="disabled")
            text.see("1.0")
            self.lyrics_panel.tkraise()
            if timed:
                self._update_lyrics_highlight(path)

        def worker():
            try:
                result = fetch_lyrics(title, artist)
                self._lyrics_q.put(lambda result=result: show_result(result))
            except Exception as exc:
                message = str(exc)
                def show_error():
                    if request_id != self._lyrics_request or self._lyrics_path != path:
                        return
                    text.configure(state="normal")
                    text.delete("1.0", "end")
                    text.insert("1.0", message + "\n\nCheck your internet connection or try another song.", "muted")
                    text.configure(state="disabled")
                self._lyrics_q.put(show_error)
        threading.Thread(target=worker, daemon=True).start()

    def _seek_from_lyrics(self, path, timestamp):
        """Jump playback to a clicked timestamp in the synced lyrics panel."""
        try:
            target = max(0.0, float(timestamp))
            if self.loaded and self.core.current() == path:
                self._seek_to(target)
            else:
                # A song can be selected in the library before it is playing.
                # Start that track at the clicked lyric rather than requiring a
                # separate click on the bottom seek bar first.
                self._play_path(path, target)
            self.status("Jumped to %s." % fmt_time(target))
        except Exception as exc:
            self.status("Couldn't jump to that lyric: %s" % shorten(exc, 60))
        return "break"

    def _update_lyrics_highlight(self, path):
        if (self._lyrics_path != path or not self._lyrics_lines
                or not self.lyrics_panel.winfo_ismapped()):
            return
        timed = self._lyrics_lines
        if timed[0][0] is None:
            return
        if self.loaded and self._lyrics_path == path:
            pos = self.clock.position()
            active = -1
            for i, (stamp, _line) in enumerate(timed):
                if stamp is not None and stamp <= pos:
                    active = i
                else:
                    break
            if active >= 0 and active != self._lyrics_last:
                text = self.lyrics_text
                text.configure(state="normal")
                text.tag_remove("current", "1.0", "end")
                text.tag_add("current", "%d.0" % (active + 1), "%d.end" % (active + 1))
                text.see("%d.0" % (active + 1))
                text.configure(state="disabled")
                self._lyrics_last = active
            self._lyrics_job = self.root.after(250, lambda: self._update_lyrics_highlight(path))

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
            self._set_art(m["title"], path)
            self._refresh_queue_preview()
            self.t_tot.configure(text=fmt_time(self.length) if self.length > 0 else "--:--")
            self._time_text = ("", "")
            self._refresh_buttons()
            self._mark_playing()
            self.open_showcase()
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
        self._refresh_queue_preview()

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

    def _vol_scale(self, value):
        frac = max(0.0, min(1.0, float(value) / 100.0))
        self.core.volume = frac
        self.audio.set_volume(frac)
        self.vol_value.configure(text="%d%%" % round(frac * 100))

    def _vol_drag(self, frac):
        # Keep the thumb and audio gain in sync continuously while dragging.
        self.vol.frac = min(1.0, max(0.0, float(frac)))
        self.vol.draw()
        self._vol_scale(self.vol.frac * 100)

    def _vol_commit(self, frac):
        self._vol_drag(frac)
        self.core.save()

    def _key_volume(self, delta):
        v = min(1.0, max(0.0, self.core.volume + delta))
        self.vol.set(v)
        self._vol_scale(v * 100)
        self.core.save()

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
        self.root.after(500, self._poll_kworb)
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
