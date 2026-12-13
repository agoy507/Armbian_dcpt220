#!/usr/bin/env python3
"""Lightweight multi-page SANE scanner WebUI server for Brother DCP-T220."""

import io
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from PIL import Image

HOST = "0.0.0.0"
PORT = 8080
BASE_DIR = "/opt/scanserver"
STATIC_DIR = os.path.join(BASE_DIR, "static")
DATA_DIR = "/tmp/scanserver_data"

SESSION_TTL_SEC = 6 * 3600
MAX_SESSIONS = 20
MAX_PAGES_PER_SESSION = 50
SCAN_TIMEOUT_SEC = 180
DEVICE_CACHE_TTL_SEC = 15.0
PRUNE_INTERVAL_SEC = 600.0
IPP_USB_HOST = "127.0.0.1"
IPP_USB_PORT = 60000

VALID_ID_RE = re.compile(r"^[a-f0-9]{8,64}$")
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
DEVICE_LINE_RE = re.compile(r"^device `([^']+)'")

ALLOWED_DPIS = (100, 200, 300, 600)
PAPER_SIZES: Dict[str, Tuple[float, float]] = {
    "a4": (210.0, 296.9),
    "letter": (215.9, 279.4),
    "a5": (148.0, 210.0),
    "ktp": (95.0, 65.0),
    "full": (215.9, 296.9),
}
EXPORT_FORMATS = ("pdf", "tiff", "jpeg", "png", "webp", "bmp")

SCAN_LOCK = threading.Lock()
META_LOCK = threading.Lock()
DEVICE_LOCK = threading.Lock()
_cached_device: Optional[str] = None
_cached_device_ts: float = 0.0
_last_prune_ts: float = 0.0


def ipp_usb_loopback_alive() -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.25)
    try:
        sock.connect((IPP_USB_HOST, IPP_USB_PORT))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def maybe_prune_old_sessions(exclude_sid: Optional[str] = None, force: bool = False) -> None:
    global _last_prune_ts
    now = time.monotonic()
    if not force and (now - _last_prune_ts) < PRUNE_INTERVAL_SEC:
        return
    _last_prune_ts = now
    prune_old_sessions(exclude_sid=exclude_sid)


def ensure_dirs() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(STATIC_DIR, exist_ok=True)


def sanitize_filename(name: str, default: str = "scan") -> str:
    cleaned = SAFE_NAME_RE.sub("_", (name or "").strip()).strip("._-")
    if not cleaned:
        cleaned = default
    return cleaned[:80]


def get_tmp_free_mb() -> int:
    try:
        st = os.statvfs("/tmp")
        return int((st.f_bavail * st.f_frsize) / (1024 * 1024))
    except OSError:
        return 0


def _run_scanimage_list() -> Optional[str]:
    proc = subprocess.run(
        ["scanimage", "-L"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=15,
    )
    airscan_dev = None
    first_dev = None
    for line in proc.stdout.splitlines():
        m = DEVICE_LINE_RE.match(line.strip())
        if not m:
            continue
        dev = m.group(1)
        if first_dev is None:
            first_dev = dev
        if dev.startswith("airscan:"):
            airscan_dev = dev
            break
    return airscan_dev or first_dev


def discover_device(force_refresh: bool = False) -> Optional[str]:
    global _cached_device, _cached_device_ts
    acquired = DEVICE_LOCK.acquire(blocking=force_refresh)
    if not acquired:
        return _cached_device
    handed_off = False
    try:
        now = time.monotonic()
        usb_alive = ipp_usb_loopback_alive()
        if _cached_device and _cached_device.startswith("airscan:") and not usb_alive:
            _cached_device = None
            _cached_device_ts = now
            if not force_refresh:
                return None
        if not force_refresh and not usb_alive and not _cached_device:
            _cached_device_ts = now
            return None
        if not force_refresh and _cached_device:
            if _cached_device.startswith("airscan:") and usb_alive:
                _cached_device_ts = now
                return _cached_device
            if (now - _cached_device_ts) < DEVICE_CACHE_TTL_SEC:
                return _cached_device
        if not force_refresh:
            def _bg_probe() -> None:
                global _cached_device, _cached_device_ts
                try:
                    _cached_device = _run_scanimage_list()
                    _cached_device_ts = time.monotonic()
                except Exception:
                    _cached_device = None
                    _cached_device_ts = time.monotonic()
                finally:
                    DEVICE_LOCK.release()

            t = threading.Thread(target=_bg_probe, daemon=True)
            t.start()
            handed_off = True
            return _cached_device
        try:
            _cached_device = _run_scanimage_list()
            _cached_device_ts = time.monotonic()
            return _cached_device
        except Exception:
            _cached_device = None
            _cached_device_ts = time.monotonic()
            return _cached_device
    finally:
        if not handed_off:
            DEVICE_LOCK.release()


def session_dir(sid: str) -> str:
    if not VALID_ID_RE.match(sid):
        raise ValueError("Invalid session ID")
    return os.path.join(DATA_DIR, sid)


def meta_path(sid: str) -> str:
    return os.path.join(session_dir(sid), "meta.json")


def page_png_path(sid: str, pid: str) -> str:
    if not VALID_ID_RE.match(pid):
        raise ValueError("Invalid page ID")
    return os.path.join(session_dir(sid), f"page_{pid}.png")


def page_thumb_path(sid: str, pid: str) -> str:
    if not VALID_ID_RE.match(pid):
        raise ValueError("Invalid page ID")
    return os.path.join(session_dir(sid), f"thumb_{pid}.jpg")


def load_meta(sid: str) -> List[Dict[str, Any]]:
    mp = meta_path(sid)
    if not os.path.exists(mp):
        return []
    with open(mp, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, list) else []


def save_meta(sid: str, pages: List[Dict[str, Any]]) -> None:
    sdir = session_dir(sid)
    os.makedirs(sdir, exist_ok=True)
    tmp_mp = os.path.join(sdir, "meta.json.tmp")
    with open(tmp_mp, "w", encoding="utf-8") as f:
        json.dump(pages, f)
    os.replace(tmp_mp, meta_path(sid))


def prune_old_sessions(exclude_sid: Optional[str] = None) -> None:
    try:
        entries = []
        now = time.time()
        for name in os.listdir(DATA_DIR):
            if not VALID_ID_RE.match(name) or name == exclude_sid:
                continue
            full = os.path.join(DATA_DIR, name)
            if not os.path.isdir(full):
                continue
            mtime = os.path.getmtime(full)
            if now - mtime > SESSION_TTL_SEC:
                shutil.rmtree(full, ignore_errors=True)
            else:
                entries.append((mtime, full))
        if len(entries) > MAX_SESSIONS:
            entries.sort(key=lambda x: x[0])
            for _, old_dir in entries[: len(entries) - MAX_SESSIONS]:
                shutil.rmtree(old_dir, ignore_errors=True)
    except OSError:
        pass


def make_thumbnail(img: Image.Image, out_path: str) -> None:
    thumb = img.copy()
    if thumb.mode != "RGB":
        thumb = thumb.convert("RGB")
    thumb.thumbnail((420, 420), Image.LANCZOS)
    tmp = out_path + ".tmp"
    thumb.save(tmp, format="JPEG", quality=80, optimize=True)
    os.replace(tmp, out_path)


def validate_scan_params(params: Dict[str, Any]) -> Tuple[int, str, str, int, int]:
    dpi = int(params.get("dpi", 200))
    if dpi not in ALLOWED_DPIS:
        raise ValueError(f"DPI tidak didukung: {dpi}")

    mode = str(params.get("mode", "Color"))
    if mode not in ("Color", "Gray", "BW"):
        raise ValueError(f"Mode tidak didukung: {mode}")

    paper = str(params.get("paper", "a4")).lower()
    if paper not in PAPER_SIZES:
        raise ValueError(f"Ukuran kertas tidak didukung: {paper}")

    brightness = max(-100, min(100, int(params.get("brightness", 0))))
    contrast = max(-100, min(100, int(params.get("contrast", 0))))
    return dpi, mode, paper, brightness, contrast


def acquire_and_scan_png(
    dpi: int, mode: str, paper: str, brightness: int, contrast: int, dest_png: str
) -> Tuple[int, int]:
    w_mm, h_mm = PAPER_SIZES[paper]
    if not SCAN_LOCK.acquire(blocking=False):
        raise RuntimeError("BUSY")

    tmp_raw = dest_png + ".raw.png"
    try:
        dev = discover_device(force_refresh=False)
        if not dev:
            dev = discover_device(force_refresh=True)
        if not dev:
            raise LookupError("Scanner tidak terdeteksi. Pastikan printer/scanner menyala dan terhubung USB.")

        sane_mode = "Color" if mode == "Color" else "Gray"

        def exec_scanimage(device_uri: str) -> subprocess.CompletedProcess:
            cmd = [
                "scanimage",
                "-d",
                device_uri,
                "--resolution",
                str(dpi),
                "--mode",
                sane_mode,
                "-l",
                "0",
                "-t",
                "0",
                "-x",
                str(w_mm),
                "-y",
                str(h_mm),
                "--brightness",
                str(brightness),
                "--contrast",
                str(contrast),
                "--format=png",
                "-o",
                tmp_raw,
            ]
            return subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=SCAN_TIMEOUT_SEC,
            )

        proc = exec_scanimage(dev)
        if proc.returncode != 0:
            refreshed = discover_device(force_refresh=True)
            if refreshed and refreshed != dev:
                proc = exec_scanimage(refreshed)
        if proc.returncode != 0 or not os.path.exists(tmp_raw) or os.path.getsize(tmp_raw) == 0:
            err = (proc.stderr or proc.stdout or "scanimage gagal").strip()
            raise OSError(f"Gagal scan: {err}")

        with Image.open(tmp_raw) as im:
            im.load()
            if mode == "BW":
                bw = im.convert("L").point(lambda p: 255 if p > 180 else 0, mode="1")
                bw.save(dest_png, format="PNG", optimize=True)
                return bw.size
            os.replace(tmp_raw, dest_png)
            return im.size
    finally:
        if os.path.exists(tmp_raw):
            try:
                os.remove(tmp_raw)
            except OSError:
                pass
        SCAN_LOCK.release()


def run_scan_to_session(sid: str, params: Dict[str, Any]) -> Dict[str, Any]:
    dpi, mode, paper, brightness, contrast = validate_scan_params(params)

    with META_LOCK:
        prune_old_sessions(exclude_sid=sid)
        existing = load_meta(sid)
        if len(existing) >= MAX_PAGES_PER_SESSION:
            raise ValueError(f"Maksimal {MAX_PAGES_PER_SESSION} halaman per sesi.")

    sdir = session_dir(sid)
    os.makedirs(sdir, exist_ok=True)
    pid = uuid.uuid4().hex[:16]
    final_png = page_png_path(sid, pid)
    final_thumb = page_thumb_path(sid, pid)

    width, height = acquire_and_scan_png(dpi, mode, paper, brightness, contrast, final_png)
    with Image.open(final_png) as im:
        im.load()
        make_thumbnail(im, final_thumb)

    entry = {
        "id": pid,
        "width": width,
        "height": height,
        "dpi": dpi,
        "mode": mode,
        "paper": paper,
        "size_bytes": os.path.getsize(final_png),
        "created_at": int(time.time()),
    }
    with META_LOCK:
        pages = load_meta(sid)
        pages.append(entry)
        save_meta(sid, pages)
    return entry


def encode_pages_payload(
    page_paths: List[Tuple[Dict[str, Any], str]], fmt: str, quality: int, base_name: str
) -> Tuple[bytes, str, str]:
    fmt = fmt.lower().strip()
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt not in EXPORT_FORMATS:
        raise ValueError(f"Format tidak didukung: {fmt}")
    quality = max(50, min(98, int(quality)))

    if fmt == "pdf":
        imgs: List[Image.Image] = []
        try:
            dpi_val = float(page_paths[0][0].get("dpi", 200))
            for meta, path in page_paths:
                im = Image.open(path)
                im.load()
                page_dpi = float(meta.get("dpi", dpi_val))
                if page_dpi > 0 and abs(page_dpi - dpi_val) > 0.5:
                    scale = dpi_val / page_dpi
                    new_w = max(1, int(round(im.width * scale)))
                    new_h = max(1, int(round(im.height * scale)))
                    im = im.resize((new_w, new_h), Image.LANCZOS)
                # Pillow 7.0.0 encodes mode "1" as uncompressed PDF; "L" stays compact & low-RAM
                if im.mode == "1":
                    im = im.convert("L")
                elif im.mode not in ("RGB", "L"):
                    im = im.convert("RGB")
                imgs.append(im)
            buf = io.BytesIO()
            imgs[0].save(
                buf,
                format="PDF",
                save_all=True,
                append_images=imgs[1:],
                resolution=dpi_val,
            )
            return buf.getvalue(), "application/pdf", f"{base_name}.pdf"
        finally:
            for im in imgs:
                try:
                    im.close()
                except Exception:
                    pass

    if fmt == "tiff":
        imgs = []
        try:
            dpi_val = float(page_paths[0][0].get("dpi", 200))
            for meta, path in page_paths:
                im = Image.open(path)
                im.load()
                page_dpi = float(meta.get("dpi", dpi_val))
                if page_dpi > 0 and abs(page_dpi - dpi_val) > 0.5:
                    scale = dpi_val / page_dpi
                    new_w = max(1, int(round(im.width * scale)))
                    new_h = max(1, int(round(im.height * scale)))
                    im = im.resize((new_w, new_h), Image.LANCZOS)
                if im.mode not in ("RGB", "L", "1"):
                    im = im.convert("RGB")
                imgs.append(im)
            for comp in ("tiff_adobe_deflate", "tiff_lzw", None):
                buf = io.BytesIO()
                try:
                    kwargs: Dict[str, Any] = {
                        "format": "TIFF",
                        "save_all": True,
                        "append_images": imgs[1:],
                        "dpi": (dpi_val, dpi_val),
                    }
                    if comp:
                        kwargs["compression"] = comp
                    imgs[0].save(buf, **kwargs)
                    return buf.getvalue(), "image/tiff", f"{base_name}.tiff"
                except Exception:
                    if comp is None:
                        raise
        finally:
            for im in imgs:
                try:
                    im.close()
                except Exception:
                    pass

    ext_map = {
        "jpeg": ("jpg", "image/jpeg", "JPEG"),
        "png": ("png", "image/png", "PNG"),
        "webp": ("webp", "image/webp", "WEBP"),
        "bmp": ("bmp", "image/bmp", "BMP"),
    }
    ext, mime, pil_fmt = ext_map[fmt]

    def encode_single(path: str) -> bytes:
        if fmt == "png":
            with open(path, "rb") as f:
                return f.read()
        with Image.open(path) as im:
            im.load()
            if fmt in ("jpeg", "bmp", "webp") and im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            buf = io.BytesIO()
            save_kwargs: Dict[str, Any] = {"format": pil_fmt}
            if fmt in ("jpeg", "webp"):
                save_kwargs["quality"] = quality
            if fmt == "jpeg":
                save_kwargs["optimize"] = True
            im.save(buf, **save_kwargs)
            return buf.getvalue()

    if len(page_paths) == 1:
        data = encode_single(page_paths[0][1])
        return data, mime, f"{base_name}.{ext}"

    zbuf = io.BytesIO()
    comp_type = zipfile.ZIP_STORED if fmt in ("jpeg", "webp") else zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(zbuf, mode="w", compression=comp_type) as zf:
        for idx, (_, path) in enumerate(page_paths, start=1):
            zf.writestr(f"{base_name}_{idx:03d}.{ext}", encode_single(path))
    return zbuf.getvalue(), "application/zip", f"{base_name}_{fmt}.zip"


def build_export_payload(
    sid: str, fmt: str, quality: int, base_name: str, single_pid: Optional[str] = None, autoclear: bool = False
) -> Tuple[bytes, str, str]:
    ensure_dirs()
    stage_dir = tempfile.mkdtemp(prefix="_export_", dir=DATA_DIR)
    staged_paths: List[Tuple[Dict[str, Any], str]] = []
    exported_ids: List[str] = []
    try:
        with META_LOCK:
            pages = load_meta(sid)
            if single_pid:
                pages = [p for p in pages if p["id"] == single_pid]
            if not pages:
                raise LookupError("Belum ada halaman untuk diekspor.")
            for idx, p in enumerate(pages):
                src = page_png_path(sid, p["id"])
                if not os.path.exists(src):
                    raise LookupError("File halaman tidak ditemukan.")
                dst = os.path.join(stage_dir, f"p_{idx:03d}.png")
                try:
                    os.link(src, dst)
                except OSError:
                    shutil.copy2(src, dst)
                staged_paths.append((dict(p), dst))
                exported_ids.append(p["id"])

        # Release META_LOCK while encoding so other session requests are not blocked
        result = encode_pages_payload(staged_paths, fmt, quality, base_name)

        if autoclear and not single_pid:
            exported_set = set(exported_ids)
            with META_LOCK:
                cur_pages = load_meta(sid)
                remaining = [p for p in cur_pages if p["id"] not in exported_set]
                for pid in exported_ids:
                    for fn in (page_png_path(sid, pid), page_thumb_path(sid, pid)):
                        if os.path.exists(fn):
                            try:
                                os.remove(fn)
                            except OSError:
                                pass
                if not remaining:
                    sdir = session_dir(sid)
                    if os.path.isdir(sdir):
                        shutil.rmtree(sdir, ignore_errors=True)
                else:
                    save_meta(sid, remaining)
        return result
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def run_quick_scan(params: Dict[str, Any]) -> Tuple[bytes, str, str]:
    dpi, mode, paper, brightness, contrast = validate_scan_params(params)
    fmt = str(params.get("format", "pdf"))
    quality = int(params.get("quality", 85))
    base_name = sanitize_filename(str(params.get("filename", "scan")), default="scan")

    ensure_dirs()
    with META_LOCK:
        maybe_prune_old_sessions(force=True)
    quick_png = os.path.join(DATA_DIR, f"_quick_{uuid.uuid4().hex[:16]}.png")
    try:
        acquire_and_scan_png(dpi, mode, paper, brightness, contrast, quick_png)
        return encode_pages_payload([({"dpi": dpi}, quick_png)], fmt, quality, base_name)
    finally:
        if os.path.exists(quick_png):
            try:
                os.remove(quick_png)
            except OSError:
                pass


class ScanRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        self.request.settimeout(30.0)
        super().setup()

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str,
        filename: Optional[str] = None,
        cache_control: str = "no-store",
    ) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("Connection", "close")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("X-Download-Filename", filename)
            self.send_header("Access-Control-Expose-Headers", "Content-Disposition, X-Download-Filename")
        self.end_headers()
        self.wfile.write(data)

    def read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        if length > 1024 * 1024:
            raise ValueError("Payload terlalu besar")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON harus berupa objek")
        return data

    def do_GET(self) -> None:
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                idx = os.path.join(STATIC_DIR, "index.html")
                with open(idx, "rb") as f:
                    self.send_bytes(200, f.read(), "text/html; charset=utf-8", cache_control="no-cache")
                return

            if path == "/api/status":
                with META_LOCK:
                    maybe_prune_old_sessions(force=False)
                refresh = qs.get("refresh", ["0"])[0] == "1"
                dev = discover_device(force_refresh=refresh)
                self.send_json(
                    200,
                    {
                        "online": bool(dev),
                        "device": dev,
                        "busy": SCAN_LOCK.locked(),
                        "tmp_free_mb": get_tmp_free_mb(),
                        "formats": list(EXPORT_FORMATS),
                        "dpis": list(ALLOWED_DPIS),
                    },
                )
                return

            m = re.match(r"^/api/session/([a-f0-9]{8,64})/pages$", path)
            if m:
                sid = m.group(1)
                with META_LOCK:
                    pages = load_meta(sid)
                self.send_json(200, {"session_id": sid, "pages": pages})
                return

            m = re.match(r"^/api/session/([a-f0-9]{8,64})/page/([a-f0-9]{8,64})/(thumb|preview)$", path)
            if m:
                sid, pid, kind = m.groups()
                if kind == "thumb":
                    tp = page_thumb_path(sid, pid)
                    if not os.path.exists(tp):
                        self.send_json(404, {"error": "Thumbnail tidak ditemukan"})
                        return
                    with open(tp, "rb") as f:
                        self.send_bytes(200, f.read(), "image/jpeg", cache_control="no-cache")
                    return
                pp = page_png_path(sid, pid)
                if not os.path.exists(pp):
                    self.send_json(404, {"error": "Halaman tidak ditemukan"})
                    return
                with Image.open(pp) as im:
                    im.load()
                    if im.mode != "RGB":
                        im = im.convert("RGB")
                    im.thumbnail((1600, 1600), Image.LANCZOS)
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=88, optimize=True)
                    self.send_bytes(200, buf.getvalue(), "image/jpeg", cache_control="no-cache")
                return

            m = re.match(r"^/api/session/([a-f0-9]{8,64})/export$", path)
            if m:
                sid = m.group(1)
                fmt = qs.get("format", ["pdf"])[0]
                quality = int(qs.get("quality", ["85"])[0])
                base_name = sanitize_filename(qs.get("filename", ["scan"])[0], default="scan")
                single_pid = qs.get("page", [None])[0]
                autoclear = qs.get("autoclear", ["0"])[0] == "1"
                if single_pid is not None and not VALID_ID_RE.match(single_pid):
                    self.send_json(400, {"error": "ID halaman tidak valid"})
                    return
                self.request.settimeout(None)
                data, mime, dl_name = build_export_payload(
                    sid, fmt, quality, base_name, single_pid=single_pid, autoclear=autoclear
                )
                self.send_bytes(200, data, mime, filename=dl_name, cache_control="no-store")
                return

            self.send_json(404, {"error": "Endpoint tidak ditemukan"})
        except LookupError as e:
            self.send_json(404, {"error": str(e)})
        except ValueError as e:
            self.send_json(400, {"error": str(e)})
        except BrokenPipeError:
            pass
        except Exception as e:
            self.send_json(500, {"error": str(e)})

    def do_POST(self) -> None:
        try:
            path = urlparse(self.path).path

            if path == "/api/quick-scan":
                body = self.read_json_body()
                self.request.settimeout(None)
                data, mime, dl_name = run_quick_scan(body)
                self.send_bytes(200, data, mime, filename=dl_name, cache_control="no-store")
                return

            m = re.match(r"^/api/session/([a-f0-9]{8,64})/scan$", path)
            if m:
                sid = m.group(1)
                body = self.read_json_body()
                self.request.settimeout(None)
                entry = run_scan_to_session(sid, body)
                with META_LOCK:
                    pages = load_meta(sid)
                self.send_json(200, {"page": entry, "pages": pages})
                return

            m = re.match(r"^/api/session/([a-f0-9]{8,64})/page/([a-f0-9]{8,64})/rotate$", path)
            if m:
                sid, pid = m.groups()
                body = self.read_json_body()
                direction = body.get("direction", "cw")
                if direction not in ("cw", "ccw"):
                    raise ValueError("Arah putar harus cw atau ccw")
                angle = -90 if direction == "cw" else 90
                with META_LOCK:
                    pages = load_meta(sid)
                    target = next((p for p in pages if p["id"] == pid), None)
                    if not target:
                        raise LookupError("Halaman tidak ditemukan")
                    pp = page_png_path(sid, pid)
                    tp = page_thumb_path(sid, pid)
                    if not os.path.exists(pp):
                        raise LookupError("File halaman tidak ditemukan")
                    with Image.open(pp) as im:
                        im.load()
                        rot = im.rotate(angle, expand=True)
                        tmp_pp = pp + ".tmp"
                        rot.save(tmp_pp, format="PNG", optimize=True)
                        os.replace(tmp_pp, pp)
                        make_thumbnail(rot, tp)
                        target["width"], target["height"] = rot.size
                        target["size_bytes"] = os.path.getsize(pp)
                    save_meta(sid, pages)
                self.send_json(200, {"page": target, "pages": pages})
                return

            m = re.match(r"^/api/session/([a-f0-9]{8,64})/reorder$", path)
            if m:
                sid = m.group(1)
                body = self.read_json_body()
                order = body.get("order")
                if not isinstance(order, list):
                    raise ValueError("order harus berupa list")
                with META_LOCK:
                    pages = load_meta(sid)
                    by_id = {p["id"]: p for p in pages}
                    if len(order) != len(pages) or set(order) != set(by_id.keys()):
                        raise ValueError("Daftar ID halaman tidak cocok")
                    new_pages = [by_id[pid] for pid in order]
                    save_meta(sid, new_pages)
                self.send_json(200, {"pages": new_pages})
                return

            self.send_json(404, {"error": "Endpoint tidak ditemukan"})
        except RuntimeError as e:
            if str(e) == "BUSY":
                self.send_json(409, {"error": "Scanner sedang memproses halaman lain. Tunggu selesai dulu."})
            else:
                self.send_json(500, {"error": str(e)})
        except LookupError as e:
            self.send_json(404, {"error": str(e)})
        except ValueError as e:
            self.send_json(400, {"error": str(e)})
        except BrokenPipeError:
            pass
        except Exception as e:
            self.send_json(500, {"error": str(e)})

    def do_DELETE(self) -> None:
        try:
            path = urlparse(self.path).path

            m = re.match(r"^/api/session/([a-f0-9]{8,64})/page/([a-f0-9]{8,64})$", path)
            if m:
                sid, pid = m.groups()
                with META_LOCK:
                    pages = load_meta(sid)
                    new_pages = [p for p in pages if p["id"] != pid]
                    if len(new_pages) == len(pages):
                        raise LookupError("Halaman tidak ditemukan")
                    for fn in (page_png_path(sid, pid), page_thumb_path(sid, pid)):
                        if os.path.exists(fn):
                            os.remove(fn)
                    save_meta(sid, new_pages)
                self.send_json(200, {"pages": new_pages})
                return

            m = re.match(r"^/api/session/([a-f0-9]{8,64})$", path)
            if m:
                sid = m.group(1)
                with META_LOCK:
                    sdir = session_dir(sid)
                    if os.path.isdir(sdir):
                        shutil.rmtree(sdir, ignore_errors=True)
                self.send_json(200, {"pages": []})
                return

            self.send_json(404, {"error": "Endpoint tidak ditemukan"})
        except LookupError as e:
            self.send_json(404, {"error": str(e)})
        except ValueError as e:
            self.send_json(400, {"error": str(e)})
        except BrokenPipeError:
            pass
        except Exception as e:
            self.send_json(500, {"error": str(e)})


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    ensure_dirs()
    server = ReusableThreadingHTTPServer((HOST, PORT), ScanRequestHandler)
    threading.Thread(target=discover_device, kwargs={"force_refresh": False}, daemon=True).start()
    print(f"ScanServer listening on http://{HOST}:{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
