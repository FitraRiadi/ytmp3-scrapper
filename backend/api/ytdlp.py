"""Pembungkus tipis untuk binary yt-dlp + ffmpeg."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import date
from pathlib import Path

from django.conf import settings

IS_WIN = os.name == "nt"

_lock = threading.RLock()
_version: str | None = None
_ffmpeg: str | None = None
_ffmpeg_checked = False

# Paket yt-dlp in-process. Binary 22 MB di bin/ butuh ~9 detik hanya untuk
# boot (PyInstaller unpack + scan antivirus) di setiap panggilan, jadi jalur
# playback memakai modul Python dan binary hanya dipakai untuk konversi MP3.
_module = None
_module_checked = False

def _host_opts() -> dict:
    """Opsi auth/jaringan untuk host yang dianggap bot oleh YouTube.

    IP datacenter (Vercel) ditolak dengan "Sign in to confirm you're not a
    bot", jadi identitas dan jalur keluar harus datang dari env.
    """
    opts: dict = {}
    proxy = os.environ.get("YTDLP_PROXY")
    if proxy:
        opts["proxy"] = proxy

    cookies = os.environ.get("YTDLP_COOKIES_FILE") or ""
    blob = os.environ.get("YTDLP_COOKIES") or ""
    if blob:
        try:
            path = Path(settings.WRITABLE_ROOT) / "cookies.txt"
            path.write_text(blob.replace("\\n", "\n"), encoding="utf-8")
            cookies = str(path)
        except OSError as exc:
            print(f"[yt-dlp] gagal menulis cookies: {exc}")
    if cookies:
        opts["cookiefile"] = cookies

    clients = [c.strip() for c in (os.environ.get("YTDLP_PLAYER_CLIENT") or "").split(",") if c.strip()]
    if clients:
        opts["extractor_args"] = {"youtube": {"player_client": clients}}
    return opts


HOST_OPTS = _host_opts()

EXTRACT_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noprogress": True,
    "format": "bestaudio[ext=m4a]/bestaudio",
    "socket_timeout": 20,
    "skip_download": True,
    "retries": 3,
    **HOST_OPTS,
}

# Daftar kandidat pencarian: metadata saja, tanpa mengekstrak URL audio tiap
# hasil. Mengekstrak 5 kandidat penuh butuh ~8 detik; flat hanya ~1 detik,
# lalu kandidat terbaik di-resolve sekali di panggilan terpisah.
FLAT_OPTS = {**EXTRACT_OPTS, "extract_flat": "in_playlist"}

_stream_lock = threading.Lock()
_stream_cache: dict[str, tuple[str, float]] = {}
STREAM_TTL = 5 * 60 * 60  # URL googlevideo biasanya berlaku ~6 jam


# ------------------------------------------------------------------ #
# util proses
# ------------------------------------------------------------------ #
def popen_kwargs() -> dict:
    """Sembunyikan jendela console di Windows."""
    if IS_WIN:
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def ytdlp_path() -> Path:
    return Path(settings.YTDLP_BIN)


def download_url() -> str:
    if IS_WIN:
        return "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
    if os.uname().sysname == "Darwin":  # pragma: no cover
        return "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_macos"
    return "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp"


def ensure_ytdlp(force: bool = False) -> Path:
    """Pastikan binary yt-dlp ada (unduh sekali kalau belum ada)."""
    path = ytdlp_path()
    with _lock:
        if path.exists() and not force:
            return path

        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".download")
        print(f"[yt-dlp] mengunduh binary ke {path} ...")
        urllib.request.urlretrieve(download_url(), tmp)
        if tmp.stat().st_size < 1_000_000:
            tmp.unlink(missing_ok=True)
            raise RuntimeError("Ukuran binary yt-dlp tidak wajar, unduhan dibatalkan.")
        tmp.replace(path)
        try:
            os.chmod(path, 0o755)
        except OSError:
            pass

        global _version
        _version = None
        print("[yt-dlp] selesai.")
        return path


def _ytdlp_module():
    """Modul yt_dlp kalau terpasang, kalau tidak ``None`` (pakai binary)."""
    global _module, _module_checked
    with _lock:
        if not _module_checked:
            _module_checked = True
            try:
                import yt_dlp  # noqa: PLC0415
            except ImportError:
                _module = None
            else:
                _module = yt_dlp
        return _module


def _extract(target: str) -> dict:
    """Ambil info satu video/hasil pencarian lewat modul (tanpa subprocess)."""
    module = _ytdlp_module()
    if module is None:
        raise RuntimeError("Modul yt-dlp tidak terpasang.")
    with module.YoutubeDL(EXTRACT_OPTS) as ydl:
        return ydl.extract_info(target, download=False)


def _flat_extract(target: str) -> dict:
    """Versi ringan ``_extract``: metadata kandidat, tanpa URL audio."""
    module = _ytdlp_module()
    if module is None:
        raise RuntimeError("Modul yt-dlp tidak terpasang.")
    with module.YoutubeDL(FLAT_OPTS) as ydl:
        return ydl.extract_info(target, download=False)


def _direct_url(info: dict) -> str:
    """URL media langsung dari hasil extract_info."""
    url = info.get("url") or ""
    if not url:
        formats = info.get("requested_formats") or []
        url = (formats[0].get("url") or "") if formats else ""
    return url


def module_version() -> str | None:
    """Versi paket yt-dlp terpasang, tanpa mengimpor modulnya (cepat)."""
    try:
        from importlib.metadata import version as dist_version  # noqa: PLC0415

        return dist_version("yt-dlp")
    except Exception:  # noqa: BLE001
        return None


def module_age_days() -> int | None:
    """Umur build yt-dlp dalam hari; versinya berformat tanggal (2026.11.23)."""
    raw = module_version() or ""
    try:
        year, month, day = (int(part) for part in raw.split(".")[:3])
        return (date.today() - date(year, month, day)).days
    except (ValueError, TypeError):
        return None


def update_module() -> tuple[bool, str]:
    """``pip install -U yt-dlp`` untuk jalur playback in-process."""
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--upgrade", "--quiet", "yt-dlp"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            **popen_kwargs(),
        )
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or "").strip()[-300:]
    return True, module_version() or ""


def startup_check() -> dict:
    """Deteksi versi yt-dlp saat server start, perbarui kalau sudah basi.

    YouTube sering mengubah sisi mereka dan yt-dlp merilis perbaikan dalam
    hitungan hari. Modul yang sudah di-import tidak bisa diganti di proses
    yang sedang berjalan, jadi pemeriksaan dilakukan sebelum request pertama
    dan ``pip install`` di sini langsung dipakai oleh import berikutnya.
    """
    current = module_version()
    age = module_age_days()
    status = {"version": current, "ageDays": age, "updated": False}
    if current is None:
        return status

    print(f"[yt-dlp] modul {current} ({age} hari)" if age is not None else f"[yt-dlp] modul {current}", flush=True)

    max_age = int(getattr(settings, "YTDLP_MAX_AGE_DAYS", 21))
    if age is not None and age > max_age and getattr(settings, "YTDLP_AUTO_UPDATE", True):
        print(f"[yt-dlp] build lebih dari {max_age} hari, memperbarui...", flush=True)
        ok, detail = update_module()
        if ok:
            status.update(version=detail, ageDays=module_age_days(), updated=True)
            print(f"[yt-dlp] diperbarui ke {detail}", flush=True)
        else:
            print(f"[yt-dlp] gagal memperbarui: {detail}", flush=True)
    return status


def version() -> str | None:
    global _version
    with _lock:
        if _version is not None:
            return _version
        detected = module_version()
        if detected:
            _version = detected
            return _version
        try:
            out = subprocess.run(
                [str(ytdlp_path()), "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=25,
                **popen_kwargs(),
            )
            _version = (out.stdout or "").strip() or None
        except Exception:
            _version = None
        return _version


def find_ffmpeg() -> str | None:
    """Cari ffmpeg di PATH atau folder winget."""
    global _ffmpeg, _ffmpeg_checked
    with _lock:
        if _ffmpeg_checked:
            return _ffmpeg
        _ffmpeg_checked = True

        candidates = [shutil.which("ffmpeg")]
        local = os.environ.get("LOCALAPPDATA")
        if IS_WIN and local:
            candidates.append(str(Path(local) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe"))

        for candidate in candidates:
            if not candidate:
                continue
            try:
                subprocess.run(
                    [candidate, "-version"],
                    capture_output=True,
                    timeout=15,
                    **popen_kwargs(),
                )
                _ffmpeg = candidate
                break
            except Exception:
                continue
        return _ffmpeg


# ------------------------------------------------------------------ #
# pencarian
# ------------------------------------------------------------------ #
def _run(args: list[str], timeout: int = 90) -> tuple[str, str]:
    proc = subprocess.run(
        [str(ytdlp_path()), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        **popen_kwargs(),
    )
    return proc.stdout or "", proc.stderr or ""


def _normalize(entry: dict) -> dict | None:
    video_id = entry.get("id") or ""
    if not isinstance(video_id, str) or len(video_id) != 11:
        return None

    thumbs = entry.get("thumbnails") or []
    usable = [t for t in thumbs if isinstance(t, dict) and t.get("url") and (t.get("width") or 0) >= 300]
    usable.sort(key=lambda t: t.get("width") or 0, reverse=True)
    thumbnail = usable[0]["url"] if usable else f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg"

    live_status = entry.get("live_status")

    return {
        "id": video_id,
        "title": entry.get("title") or entry.get("fulltitle") or "Tanpa judul",
        "channel": entry.get("channel") or entry.get("uploader") or "Unknown",
        "channelVerified": bool(entry.get("channel_is_verified")),
        "duration": int(entry.get("duration") or 0),
        "viewCount": int(entry.get("view_count") or 0),
        "thumbnail": thumbnail,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "live": bool(live_status and live_status != "not_live"),
    }


def _is_youtube_url(value: str) -> bool:
    return value.startswith(("http://", "https://")) and ("youtube.com" in value or "youtu.be" in value)


def search(query: str, limit: int = 5) -> list[dict]:
    """Cari di YouTube tanpa API key: 'ytsearchN:<query>'."""
    query = (query or "").strip()
    if not query:
        raise ValueError("Kata kunci kosong")

    limit = max(1, min(int(limit or 5), settings.MAX_RESULTS))
    is_url = _is_youtube_url(query)

    if not is_url and _ytdlp_module() is not None:
        try:
            payload = _flat_extract(f"ytsearch{limit}:{query}")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(_short_error(str(exc))) from exc
        results, seen = [], set()
        for entry in payload.get("entries") or []:
            item = _normalize(entry)
            if not item or item["id"] in seen:
                continue
            seen.add(item["id"])
            results.append(item)
            if len(results) >= limit:
                break
        if results:
            return results
        raise RuntimeError("Tidak ada hasil dari YouTube.")

    args = (
        [query, "--dump-single-json", "--no-playlist", "--no-warnings", "--no-flat-playlist"]
        if is_url
        else [f"ytsearch{limit}:{query}", "--flat-playlist", "--dump-json", "--no-warnings", "--ignore-errors"]
    )
    args += ["--socket-timeout", "20", "--extractor-retries", "2"]

    stdout, stderr = _run(args, timeout=90)
    raw = (stdout or "").strip()
    entries: list[dict] = []

    if is_url:
        try:
            payload = json.loads(raw)
            entries = payload.get("entries") or [payload]
        except json.JSONDecodeError:
            entries = []
    else:
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    if not entries:
        detail = " ".join((stderr or "").strip().splitlines()[-3:]) or "Tidak ada hasil dari YouTube."
        raise RuntimeError(_short_error(detail))

    results, seen = [], set()
    for entry in entries:
        item = _normalize(entry)
        if not item or item["id"] in seen:
            continue
        seen.add(item["id"])
        results.append(item)
        if len(results) >= limit:
            break
    return results


# ------------------------------------------------------------------ #
# stream langsung (tanpa file MP3)
# ------------------------------------------------------------------ #
def _cache_stream(video_id: str, url: str) -> None:
    with _stream_lock:
        _stream_cache[video_id] = (url, _url_expiry(url))


def _url_expiry(url: str) -> float:
    """Ambil waktu kedaluwarsa dari parameter expire= milik URL googlevideo."""
    match = re.search(r"[?&]expire=(\d+)", url)
    if match:
        try:
            # sisakan margin 60 detik supaya tidak mati di tengah playback
            return max(float(match.group(1)) - 60, time.time() + 60)
        except ValueError:
            pass
    return time.time() + STREAM_TTL


def resolve_stream(video_id: str, force: bool = False) -> str:
    """Resolve URL audio langsung dari YouTube (di-cache sampai mendekati expire)."""
    video_id = (video_id or "").strip()
    if len(video_id) != 11:
        raise ValueError("ID video tidak valid")

    now = time.time()
    with _stream_lock:
        cached = _stream_cache.get(video_id)
        if cached and not force and cached[1] > now:
            return cached[0]
        # buang entri kedaluwarsa lain sekalian
        for key, (_, expires_at) in list(_stream_cache.items()):
            if expires_at <= now:
                _stream_cache.pop(key, None)

    module = _ytdlp_module()
    if module is not None:
        # In-process: tidak ada boot binary ~9 detik per play.
        info = _extract(f"https://www.youtube.com/watch?v={video_id}")
        url = _direct_url(info)
        if not url:
            raise RuntimeError("Tidak ada URL audio.")
        _cache_stream(video_id, url)
        return url

    stdout, stderr = _run(
        [
            f"https://www.youtube.com/watch?v={video_id}",
            "-f",
            "bestaudio[ext=m4a]/bestaudio",
            "--no-playlist",
            "--no-warnings",
            "-g",
            "--socket-timeout",
            "20",
            "--extractor-retries",
            "2",
        ],
        timeout=60,
    )

    url = next(
        (line.strip() for line in (stdout or "").splitlines() if line.strip().startswith("http")),
        "",
    )
    if not url:
        detail = " ".join((stderr or "").strip().splitlines()[-3:]) or "Tidak ada URL audio."
        raise RuntimeError(_short_error(detail))

    _cache_stream(video_id, url)
    return url


def clear_stream_cache(video_id: str | None = None) -> None:
    with _stream_lock:
        if video_id:
            _stream_cache.pop(video_id, None)
        else:
            _stream_cache.clear()


def _search_result_item(info: dict) -> dict:
    """Bentuk item hasil pencarian yang sama dengan ``_normalize``."""
    video_id = info.get("id") or ""
    return {
        "id": video_id,
        "title": info.get("title") or "Tanpa judul",
        "channel": info.get("channel") or info.get("uploader") or "Unknown",
        "channelVerified": bool(info.get("channel_is_verified")),
        "duration": int(info.get("duration") or 0),
        "thumbnail": info.get("thumbnail")
        or f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "live": bool(info.get("live_status") and info["live_status"] != "not_live"),
    }


def resolve_search(query: str, limit: int = 1) -> dict:
    """Cari di YouTube dan langsung ambil URL audio kandidat teratas.

    Satu panggilan ke paket yt-dlp in-process, tanpa boot binary ~9 detik.
    Kandidat yang dikembalikan sudah membawa URL audio langsung, jadi
    ``/api/stream/<id>`` tidak perlu resolve ulang. ``limit`` > 1 ikut
    di-resolve (masing-masing menambah ~2-3 detik), tapi Musicly memakai 1.
    """
    query = (query or "").strip()
    if not query:
        raise ValueError("Kata kunci kosong")

    target = query if _is_youtube_url(query) else f"ytsearch{max(1, int(limit or 1))}:{query}"

    if _ytdlp_module() is not None:
        try:
            info = _extract(target)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(_short_error(str(exc))) from exc

        entries = info.get("entries") if info.get("_type") == "playlist" else [info]
        results = []
        for entry in entries or []:
            if not entry or len(entry.get("id") or "") != 11:
                continue
            url = _direct_url(entry)
            if url:
                _cache_stream(entry["id"], url)
            results.append({**_search_result_item(entry), "resolved": bool(url)})
        if results:
            return {"results": results}
        raise RuntimeError("Tidak ada hasil dari YouTube.")

    stdout, stderr = _run(
        [
            f"ytsearch1:{query}",
            "-f",
            "bestaudio[ext=m4a]/bestaudio",
            "--no-playlist",
            "--no-warnings",
            "--print",
            "%(id)s\u001f%(duration)s\u001f%(channel)s\u001f%(channel_is_verified)s\u001f%(title)s\u001f%(url)s",
            "--socket-timeout",
            "20",
            "--extractor-retries",
            "2",
        ],
        timeout=90,
    )

    for line in (stdout or "").splitlines():
        parts = line.split("\u001f")
        if len(parts) < 6:
            continue
        video_id, duration, channel, verified, title, url = parts[:6]
        if len(video_id) != 11 or not url.startswith("http"):
            continue
        _cache_stream(video_id, url)
        return {
            "results": [
                {
                    "id": video_id,
                    "title": title or "Tanpa judul",
                    "channel": channel or "Unknown",
                    "channelVerified": verified == "True",
                    "duration": int(float(duration)) if duration.replace(".", "", 1).isdigit() else 0,
                    "thumbnail": f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
                    "url": f"https://www.youtube.com/watch?v={video_id}",
                    "live": False,
                    "resolved": True,
                }
            ]
        }

    detail = " ".join((stderr or "").strip().splitlines()[-3:]) or "Tidak ada hasil dari YouTube."
    raise RuntimeError(_short_error(detail))


def _short_error(text: str) -> str:
    text = (text or "").replace("ERROR:", "").strip()
    if any(k in text.lower() for k in ("sign in to confirm", "bot", "403")):
        return "YouTube menolak permintaan (bot check). Coba lagi atau update yt-dlp."
    return text[:300] or "yt-dlp gagal tanpa pesan."
