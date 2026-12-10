import datetime
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("SCAN_PORT", "8083"))
OUTPUT_ROOT = os.path.realpath(os.environ.get("SCAN_OUTPUT_ROOT", "/srv/kunst"))
DATA_DIR = os.path.realpath(os.environ.get("SCAN_DATA_DIR", "/data"))
FILEBROWSER_URL = os.environ.get("FILEBROWSER_URL", "").rstrip("/")
HISTORY_PATH = os.path.join(DATA_DIR, "history.json")
PREVIEW_PATH = os.path.join(DATA_DIR, "preview.jpg")

BED_W_MM = 216.0
BED_H_MM = 297.0

ALLOWED_MODES = {
    "48 bits color",
    "16 bits gray",
    "Color",
    "Gray",
    "Lineart",
}
ALLOWED_RESOLUTIONS = {75, 150, 300, 600, 1200, 2400, 4800}
ALLOWED_FORMATS = {"tiff", "png", "jpeg"}

os.makedirs(DATA_DIR, exist_ok=True)

state_lock = threading.Lock()
job_state = {
    "busy": False,
    "kind": None,        # "scan" | "preview"
    "stage": "idle",     # idle | scanning | processing | done | error
    "message": "Bereit",
    "started_at": None,
    "finished_at": None,
    "error": None,
    "result": None,
    "params": None,
    "preview_ts": os.path.getmtime(PREVIEW_PATH) if os.path.exists(PREVIEW_PATH) else None,
}
device_cache = {
    "checked_at": 0.0,
    "device": None,
    "label": None,
}


def load_history():
    try:
        with open(HISTORY_PATH, "r", encoding="utf-8") as f:
            items = json.load(f)
            if isinstance(items, list):
                # Keep only entries whose file still exists (or show existence flag)
                out = []
                for it in items[:30]:
                    rel = it.get("rel_path", "")
                    full = safe_resolve_target(rel) if rel else None
                    it["exists"] = bool(full and os.path.isfile(full))
                    out.append(it)
                return out
    except Exception:
        pass
    return []


def save_history_entry(entry):
    items = load_history()
    items.insert(0, entry)
    items = items[:30]
    tmp = HISTORY_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    os.replace(tmp, HISTORY_PATH)


def safe_resolve_target(rel_path):
    rel_path = (rel_path or "").strip().lstrip("/")
    candidate = os.path.realpath(os.path.join(OUTPUT_ROOT, rel_path))
    if candidate == OUTPUT_ROOT or candidate.startswith(OUTPUT_ROOT + os.sep):
        return candidate
    return None


def list_folders():
    folders = []
    if not os.path.isdir(OUTPUT_ROOT):
        return ["Scans_Eingang"]
    for root, dirs, _ in os.walk(OUTPUT_ROOT):
        dirs[:] = sorted([d for d in dirs if not d.startswith(".") and not d.startswith("$")])
        rel = os.path.relpath(root, OUTPUT_ROOT)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if rel != ".":
            folders.append(rel.replace(os.sep, "/"))
        if depth >= 2:
            dirs[:] = []
    # Put Scans_Eingang first, then Solargrafie/*, then rest
    def sort_key(p):
        if p == "Scans_Eingang":
            return (0, p)
        if p.startswith("Solargrafie"):
            return (1, p)
        if p.startswith("Bilder_"):
            return (2, p)
        return (3, p)

    folders.sort(key=sort_key)
    if not folders:
        folders = [""]
    return folders


def detect_scanner(force=False):
    now = time.time()
    with state_lock:
        if job_state["busy"]:
            return device_cache["device"], device_cache["label"]
        if not force and (now - device_cache["checked_at"] < 5.0):
            return device_cache["device"], device_cache["label"]

    device = None
    label = None
    try:
        proc = subprocess.run(
            ["scanimage", "-f", "%d|%v %m%n"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        for line in proc.stdout.splitlines():
            line = line.strip()
            if line.startswith("pixma:"):
                parts = line.split("|", 1)
                device = parts[0].strip()
                label = parts[1].strip() if len(parts) > 1 else "Canon LiDE 400"
                break
    except Exception:
        pass

    with state_lock:
        device_cache["checked_at"] = time.time()
        device_cache["device"] = device
        device_cache["label"] = label
    return device, label


def parse_tiffinfo(path):
    info = {}
    try:
        proc = subprocess.run(["tiffinfo", path], capture_output=True, text=True, timeout=10)
        txt = proc.stdout + "\n" + proc.stderr
        m_dim = re.search(r"Image Width:\s*(\d+)\s+Image Length:\s*(\d+)", txt)
        if m_dim:
            info["width_px"] = int(m_dim.group(1))
            info["height_px"] = int(m_dim.group(2))
        m_bps = re.search(r"Bits/Sample:\s*(\d+)", txt)
        if m_bps:
            info["bits_per_sample"] = int(m_bps.group(1))
        m_spp = re.search(r"Samples/Pixel:\s*(\d+)", txt)
        if m_spp:
            info["samples_per_pixel"] = int(m_spp.group(1))
        m_res = re.search(r"Resolution:\s*([\d.]+),\s*([\d.]+)", txt)
        if m_res:
            info["dpi_x"] = int(round(float(m_res.group(1))))
            info["dpi_y"] = int(round(float(m_res.group(2))))
        if "bits_per_sample" in info and "samples_per_pixel" in info:
            total_bits = info["bits_per_sample"] * info["samples_per_pixel"]
            chan = "RGB" if info["samples_per_pixel"] == 3 else ("Graustufen" if info["samples_per_pixel"] == 1 else f"{info['samples_per_pixel']} Kanäle")
            info["summary"] = f"{total_bits}-Bit {chan} ({info['samples_per_pixel']}×{info['bits_per_sample']} Bit)"
    except Exception:
        pass
    return info


def sanitize_name(name):
    name = (name or "").strip()
    name = re.sub(r"[^A-Za-z0-9äöüÄÖÜß._ -]+", "_", name)
    name = re.sub(r"\s+", "_", name).strip("._-")
    return name[:80]


def unique_filepath(folder, stem, ext):
    candidate = os.path.join(folder, f"{stem}.{ext}")
    if not os.path.exists(candidate):
        return candidate
    idx = 2
    while True:
        candidate = os.path.join(folder, f"{stem}_{idx}.{ext}")
        if not os.path.exists(candidate):
            return candidate
        idx += 1


def convert_to_jpeg(src_tif, dst_jpg, quality=92, max_dim=None):
    # libvips handles 16-bit RGB (48-bit), 16-bit gray, 8-bit RGB, 8-bit gray cleanly!
    if max_dim:
        cmd = [
            "vips",
            "thumbnail",
            src_tif,
            f"{dst_jpg}[Q={quality},strip]",
            str(max_dim),
            "--size", "down",
        ]
    else:
        cmd = [
            "vips",
            "jpegsave",
            src_tif,
            dst_jpg,
            "--Q", str(quality),
        ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if proc.returncode != 0:
        raise RuntimeError(f"JPEG-Konvertierung fehlgeschlagen: {proc.stderr.strip()}")


def convert_to_png(src_tif, dst_png):
    cmd = ["vips", "pngsave", src_tif, dst_png, "--compression", "6"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(f"PNG-Konvertierung fehlgeschlagen: {proc.stderr.strip()}")


def run_preview_worker(device):
    tmp_tif = os.path.join(DATA_DIR, "preview.tmp.tif")
    tmp_jpg = os.path.join(DATA_DIR, "preview.tmp.jpg")
    try:
        with state_lock:
            job_state["stage"] = "scanning"
            job_state["message"] = "Vorschau wird gescannt (75 DPI)..."

        cmd = [
            "scanimage",
            "-d", device,
            "--source", "Flatbed",
            "--mode", "Color",
            "--resolution", "75",
            "-l", "0",
            "-t", "0",
            "-x", str(BED_W_MM),
            "-y", str(BED_H_MM),
            "--format=tiff",
        ]
        with open(tmp_tif, "wb") as out_f:
            proc = subprocess.run(cmd, stdout=out_f, stderr=subprocess.PIPE, timeout=120)

        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"scanimage Fehler ({proc.returncode}): {err}")

        with state_lock:
            job_state["stage"] = "processing"
            job_state["message"] = "Vorschau wird aufbereitet..."

        convert_to_jpeg(tmp_tif, tmp_jpg, quality=85, max_dim=1400)
        os.replace(tmp_jpg, PREVIEW_PATH)
        ts = os.path.getmtime(PREVIEW_PATH)

        with state_lock:
            job_state["busy"] = False
            job_state["stage"] = "done"
            job_state["message"] = "Vorschau fertig"
            job_state["finished_at"] = time.time()
            job_state["preview_ts"] = ts
            job_state["result"] = {"preview_ts": ts}
    except Exception as e:
        with state_lock:
            job_state["busy"] = False
            job_state["stage"] = "error"
            job_state["message"] = "Fehler bei Vorschau"
            job_state["error"] = str(e)
            job_state["finished_at"] = time.time()
    finally:
        for p in (tmp_tif, tmp_jpg):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


def run_scan_worker(device, params):
    target_dir_abs = safe_resolve_target(params["target_dir"])
    os.makedirs(target_dir_abs, exist_ok=True)

    ts_str = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    bit_tag = {
        "48 bits color": "48bit",
        "16 bits gray": "16bit-gray",
        "Color": "24bit",
        "Gray": "8bit-gray",
        "Lineart": "lineart",
    }.get(params["mode"], "scan")

    prefix = sanitize_name(params.get("name")) or ("Solarografie" if params.get("workflow") == "solarografie" else "Scan")
    stem = f"{ts_str}_{prefix}_{params['resolution']}dpi_{bit_tag}"
    ext = "tif" if params["format"] == "tiff" else ("jpg" if params["format"] == "jpeg" else "png")

    final_path = unique_filepath(target_dir_abs, stem, ext)
    tmp_raw_tif = os.path.join(target_dir_abs, f".scanning_{uuid.uuid4().hex[:8]}.tif")

    try:
        with state_lock:
            job_state["stage"] = "scanning"
            job_state["message"] = f"Scannt ({params['resolution']} DPI, {params['mode']})..."

        cmd = [
            "scanimage",
            "-d", device,
            "--source", "Flatbed",
            "--mode", params["mode"],
            "--resolution", str(params["resolution"]),
            "-l", f"{params['l']:.2f}",
            "-t", f"{params['t']:.2f}",
            "-x", f"{params['x']:.2f}",
            "-y", f"{params['y']:.2f}",
            "--format=tiff",
        ]
        with open(tmp_raw_tif, "wb") as out_f:
            proc = subprocess.run(cmd, stdout=out_f, stderr=subprocess.PIPE, timeout=900)

        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"scanimage Fehler ({proc.returncode}): {err}")

        if not os.path.exists(tmp_raw_tif) or os.path.getsize(tmp_raw_tif) < 128:
            raise RuntimeError("Scanner hat eine leere Datei geliefert.")

        verified = parse_tiffinfo(tmp_raw_tif)
        preview_rel = None

        with state_lock:
            job_state["stage"] = "processing"
            job_state["message"] = "Datei wird gespeichert & geprüft..."

        if params["format"] == "tiff":
            # Raw untouched TIFF straight from scanimage!
            os.replace(tmp_raw_tif, final_path)
            if params.get("make_preview_jpg"):
                prev_stem = os.path.splitext(os.path.basename(final_path))[0] + "_preview"
                prev_path = unique_filepath(target_dir_abs, prev_stem, "jpg")
                convert_to_jpeg(final_path, prev_path, quality=90, max_dim=2200)
                preview_rel = os.path.relpath(prev_path, OUTPUT_ROOT).replace(os.sep, "/")
        elif params["format"] == "png":
            convert_to_png(tmp_raw_tif, final_path)
            os.remove(tmp_raw_tif)
        elif params["format"] == "jpeg":
            convert_to_jpeg(tmp_raw_tif, final_path, quality=95)
            os.remove(tmp_raw_tif)

        size_bytes = os.path.getsize(final_path)
        rel_path = os.path.relpath(final_path, OUTPUT_ROOT).replace(os.sep, "/")
        rel_dir = os.path.dirname(rel_path)

        entry = {
            "id": uuid.uuid4().hex[:12],
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "filename": os.path.basename(final_path),
            "rel_path": rel_path,
            "rel_dir": rel_dir,
            "preview_rel_path": preview_rel,
            "size_bytes": size_bytes,
            "mode": params["mode"],
            "resolution": params["resolution"],
            "format": params["format"],
            "dims_mm": f"{params['x']:.0f}×{params['y']:.0f} mm",
            "crop": {"l": params["l"], "t": params["t"], "x": params["x"], "y": params["y"]},
            "verified": verified,
            "exists": True,
        }
        save_history_entry(entry)

        with state_lock:
            job_state["busy"] = False
            job_state["stage"] = "done"
            job_state["message"] = f"Gespeichert: {entry['filename']}"
            job_state["finished_at"] = time.time()
            job_state["result"] = entry
    except Exception as e:
        if os.path.exists(tmp_raw_tif):
            try:
                os.remove(tmp_raw_tif)
            except OSError:
                pass
        with state_lock:
            job_state["busy"] = False
            job_state["stage"] = "error"
            job_state["message"] = "Scan fehlgeschlagen"
            job_state["error"] = str(e)
            job_state["finished_at"] = time.time()


class ScannerHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {self.address_string()} {fmt % args}", flush=True)

    def send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/health":
            return self.send_json(200, {"status": "ok"})

        if path == "/" or path == "/index.html":
            with open("/app/index.html", "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/status":
            qs = urllib.parse.parse_qs(parsed.query)
            force = qs.get("refresh", ["0"])[0] == "1"
            device, label = detect_scanner(force=force)
            with state_lock:
                st = dict(job_state)
            if st["busy"] and st["started_at"]:
                st["elapsed_sec"] = round(time.time() - st["started_at"], 1)
            else:
                st["elapsed_sec"] = 0
            return self.send_json(200, {
                "scanner_ready": bool(device),
                "device": device,
                "label": label or "Canon CanoScan LiDE 400",
                "bed_w_mm": BED_W_MM,
                "bed_h_mm": BED_H_MM,
                "filebrowser_url": FILEBROWSER_URL,
                "folders": list_folders(),
                "job": st,
                "history": load_history(),
            })

        if path == "/api/preview.jpg":
            if not os.path.isfile(PREVIEW_PATH):
                return self.send_json(404, {"error": "Noch keine Vorschau vorhanden."})
            with open(PREVIEW_PATH, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/download":
            qs = urllib.parse.parse_qs(parsed.query)
            rel = qs.get("path", [""])[0]
            full = safe_resolve_target(rel)
            if not full or not os.path.isfile(full):
                return self.send_json(404, {"error": "Datei nicht gefunden."})
            fname = os.path.basename(full)
            size = os.path.getsize(full)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
            self.send_header("Content-Length", str(size))
            self.end_headers()
            with open(full, "rb") as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return

        self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/preview":
            device, _ = detect_scanner(force=True)
            if not device:
                return self.send_json(503, {"error": "Canon LiDE 400 wurde nicht gefunden. Ist er per USB angeschlossen?"})
            with state_lock:
                if job_state["busy"]:
                    return self.send_json(409, {"error": "Es läuft bereits ein Scan-Vorgang."})
                job_state.update({
                    "busy": True,
                    "kind": "preview",
                    "stage": "scanning",
                    "message": "Starte Vorschau-Scan (75 DPI)...",
                    "started_at": time.time(),
                    "finished_at": None,
                    "error": None,
                    "result": None,
                    "params": None,
                })
            threading.Thread(target=run_preview_worker, args=(device,), daemon=True).start()
            return self.send_json(202, {"status": "started"})

        if path == "/api/scan":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(length, 65536))
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                return self.send_json(400, {"error": "Ungültige JSON-Anfrage."})

            mode = body.get("mode", "48 bits color")
            if mode not in ALLOWED_MODES:
                return self.send_json(400, {"error": f"Ungültiger Farbmodus: {mode}"})

            try:
                resolution = int(body.get("resolution", 1200))
            except Exception:
                return self.send_json(400, {"error": "Ungültige Auflösung."})
            if resolution not in ALLOWED_RESOLUTIONS:
                return self.send_json(400, {"error": f"Auflösung nicht unterstützt: {resolution}"})

            fmt = str(body.get("format", "tiff")).lower()
            if fmt not in ALLOWED_FORMATS:
                return self.send_json(400, {"error": f"Format nicht unterstützt: {fmt}"})

            try:
                l = max(0.0, min(BED_W_MM - 5.0, float(body.get("l", 0))))
                t = max(0.0, min(BED_H_MM - 5.0, float(body.get("t", 0))))
                x = max(5.0, min(BED_W_MM - l, float(body.get("x", BED_W_MM))))
                y = max(5.0, min(BED_H_MM - t, float(body.get("y", BED_H_MM))))
            except Exception:
                return self.send_json(400, {"error": "Ungültige Scan-Koordinaten."})

            target_dir = str(body.get("target_dir", "Scans_Eingang")).strip().strip("/")
            resolved_dir = safe_resolve_target(target_dir)
            if not resolved_dir:
                return self.send_json(400, {"error": "Ungültiger Zielordner."})

            device, _ = detect_scanner(force=True)
            if not device:
                return self.send_json(503, {"error": "Canon LiDE 400 wurde nicht gefunden. Ist er per USB angeschlossen?"})

            params = {
                "workflow": str(body.get("workflow", "normal")),
                "mode": mode,
                "resolution": resolution,
                "format": fmt,
                "l": round(l, 2),
                "t": round(t, 2),
                "x": round(x, 2),
                "y": round(y, 2),
                "target_dir": target_dir,
                "name": str(body.get("name", "")),
                "make_preview_jpg": bool(body.get("make_preview_jpg", False)),
            }

            with state_lock:
                if job_state["busy"]:
                    return self.send_json(409, {"error": "Es läuft bereits ein Scan-Vorgang."})
                job_state.update({
                    "busy": True,
                    "kind": "scan",
                    "stage": "scanning",
                    "message": f"Starte Scan ({resolution} DPI, {mode})...",
                    "started_at": time.time(),
                    "finished_at": None,
                    "error": None,
                    "result": None,
                    "params": params,
                })

            threading.Thread(target=run_scan_worker, args=(device, params), daemon=True).start()
            return self.send_json(202, {"status": "started", "params": params})

        self.send_json(404, {"error": "Not found"})


if __name__ == "__main__":
    print(f"sdev Scanner Web UI listening on 0.0.0.0:{PORT} (output: {OUTPUT_ROOT})", flush=True)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), ScannerHandler)

    def handle_sigterm(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_sigterm)
    signal.signal(signal.SIGINT, handle_sigterm)
    try:
        server.serve_forever()
    finally:
        server.server_close()
