#!/usr/bin/env python3
"""
Baixador: cola o link (Instagram, YouTube, TikTok...) e baixa o video.
Sem anuncio, roda so no seu computador (localhost).

Uso:
    pip3 install -U yt-dlp
    brew install ffmpeg        # recomendado (junta video+audio e gera MP3)
    python3 server.py

Opcional (Instagram/YouTube que pedem login):
    COOKIES_BROWSER=chrome python3 server.py     # ou safari, firefox, brave...
"""
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

try:
    import yt_dlp
except ImportError:
    raise SystemExit("Falta o yt-dlp. Rode: pip3 install -U yt-dlp")

HOST = "127.0.0.1"  # so o seu PC acessa
PORT = int(os.environ.get("PORT", "8000"))
ALLOWED_HOSTS = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}
COOKIES_BROWSER = os.environ.get("COOKIES_BROWSER")
TMP_ROOT = tempfile.mkdtemp(prefix="baixador_")
HAS_FFMPEG = shutil.which("ffmpeg") is not None
MAX_AGE = 30 * 60  # apaga arquivos com mais de 30 min

JOBS = {}
LOCK = threading.Lock()

INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")


def cleanup_loop():
    while True:
        time.sleep(60)
        now = time.time()
        with LOCK:
            old = [k for k, v in JOBS.items() if v["status"] != "running" and now - v["ts"] > MAX_AGE]
            for k in old:
                shutil.rmtree(os.path.join(TMP_ROOT, k), ignore_errors=True)
                JOBS.pop(k, None)


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|\n\r\t]', " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:120] or "video"


def build_opts(job_dir, fmt, quality):
    opts = {
        "outtmpl": os.path.join(job_dir, "media.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
    }
    if COOKIES_BROWSER:
        opts["cookiesfrombrowser"] = (COOKIES_BROWSER,)

    if fmt == "audio":
        if HAS_FFMPEG:
            kbps = quality if quality in ("128", "192", "320") else "192"
            opts["format"] = "bestaudio/best"
            opts["postprocessors"] = [
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": kbps}
            ]
        else:
            opts["format"] = "bestaudio[ext=m4a]/bestaudio"
    else:
        h = f"[height<={quality}]" if quality in ("1080", "720", "480") else ""
        if HAS_FFMPEG:
            # prefere H.264 (toca em QuickTime/iPhone), com plano B
            opts["format"] = (
                f"bv*{h}[vcodec^=avc1]+ba[ext=m4a]/bv*{h}[ext=mp4]+ba[ext=m4a]/bv*{h}+ba/b{h}/b"
            )
            opts["merge_output_format"] = "mp4"
        else:
            opts["format"] = f"b{h}[ext=mp4]/b{h}/b"
    return opts


def run_job(job_id, url, fmt, quality):
    job = JOBS[job_id]
    job_dir = os.path.join(TMP_ROOT, job_id)
    os.makedirs(job_dir, exist_ok=True)
    finished = set()
    state = {"got_title": False}

    def on_progress(d):
        info = d.get("info_dict") or {}
        if info.get("title") and not state["got_title"]:
            job["title"] = safe_name(info["title"])
            state["got_title"] = True
        n = len(info.get("requested_formats") or []) or 1
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            cur = min(1.0, (d.get("downloaded_bytes") or 0) / total) if total else 0.0
            job["stage"] = "Baixando"
            job["percent"] = round(min(95.0, (len(finished) + cur) / n * 95), 1)
        elif d["status"] == "finished":
            finished.add(d.get("filename"))
            job["percent"] = round(min(95.0, len(finished) / n * 95), 1)

    def on_pp(d):
        if d["status"] == "started":
            job["stage"] = "Finalizando"
            job["percent"] = max(job["percent"], 96.0)

    try:
        opts = build_opts(job_dir, fmt, quality)
        opts["progress_hooks"] = [on_progress]
        opts["postprocessor_hooks"] = [on_pp]
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)

        files = [
            os.path.join(job_dir, f)
            for f in os.listdir(job_dir)
            if not f.endswith((".part", ".ytdl", ".temp"))
        ]
        if not files:
            raise ValueError("O download terminou mas nenhum arquivo foi gerado.")
        path = max(files, key=os.path.getsize)
        title = safe_name((info or {}).get("title") or job["title"])
        job.update(
            title=title,
            path=path,
            name=title + os.path.splitext(path)[1],
            link="/file/" + job_id,
            percent=100.0,
            stage="Pronto",
            status="done",
        )
    except yt_dlp.utils.DownloadError as e:
        msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).replace("ERROR: ", "")
        job.update(status="error", error=msg[:400])
        shutil.rmtree(job_dir, ignore_errors=True)
    except Exception as e:  # noqa: BLE001
        job.update(status="error", error=str(e)[:400])
        shutil.rmtree(job_dir, ignore_errors=True)
    finally:
        job["ts"] = time.time()


def create_job(url, fmt, quality):
    if not re.match(r"^https?://", url, re.I):
        raise ValueError("Isso não parece um link. Ele tem que começar com http:// ou https://")
    job_id = uuid.uuid4().hex
    with LOCK:
        JOBS[job_id] = {
            "status": "running", "stage": "Preparando", "percent": 0.0,
            "title": url, "ts": time.time(),
        }
    threading.Thread(target=run_job, args=(job_id, url, fmt, quality), daemon=True).start()
    return job_id


def public_view(job):
    return {k: job.get(k) for k in ("status", "stage", "percent", "title", "link", "error")}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # terminal limpo

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self):
        # bloqueia outros sites tentando falar com o seu localhost
        if self.headers.get("Host", "") not in ALLOWED_HOSTS:
            self.send_error(403)
            return False
        return True

    def do_GET(self):
        if not self._host_ok():
            return

        if self.path in ("/", "/index.html"):
            try:
                with open(INDEX_PATH, "rb") as fh:
                    body = fh.read()
            except OSError:
                self.send_error(500, "index.html nao encontrado (precisa ficar na mesma pasta do server.py)")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/api/config":
            self._json(200, {"ffmpeg": HAS_FFMPEG})
            return

        m = re.match(r"^/api/jobs/([0-9a-f]{32})$", self.path)
        if m:
            job = JOBS.get(m.group(1))
            if not job:
                self._json(404, {"error": "Download não encontrado."})
            else:
                self._json(200, public_view(job))
            return

        m = re.match(r"^/file/([0-9a-f]{32})$", self.path)
        if m:
            job = JOBS.get(m.group(1))
            if not job or job.get("status") != "done" or not os.path.exists(job["path"]):
                self.send_error(404, "Arquivo expirou. Gera de novo.")
                return
            size = os.path.getsize(job["path"])
            ext = os.path.splitext(job["path"])[1]
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="video{ext}"; filename*=UTF-8\'\'' + quote(job["name"]),
            )
            self.end_headers()
            with open(job["path"], "rb") as fh:
                shutil.copyfileobj(fh, self.wfile)
            return

        self.send_error(404)

    def do_POST(self):
        if not self._host_ok():
            return
        if self.path != "/api/jobs":
            self.send_error(404)
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(n) or b"{}")
            url = str(data.get("url", "")).strip()
            fmt = "audio" if data.get("fmt") == "audio" else "video"
            quality = str(data.get("quality", "best"))
            self._json(200, {"id": create_job(url, fmt, quality)})
        except ValueError as e:
            self._json(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            self._json(500, {"error": "Erro interno: " + str(e)[:200]})


def main():
    threading.Thread(target=cleanup_loop, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    url = f"http://localhost:{PORT}"
    print(f"Baixador rodando em {url}  (Ctrl+C pra parar)")
    if not HAS_FFMPEG:
        print("Aviso: ffmpeg nao encontrado. Instale com 'brew install ffmpeg' pra MP3 e YouTube em qualidade maxima.")
    threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutil.rmtree(TMP_ROOT, ignore_errors=True)


if __name__ == "__main__":
    main()
