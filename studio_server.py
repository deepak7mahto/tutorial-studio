#!/usr/bin/env python3
"""Local Web Studio HTTP + SSE server for tutorial-studio."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

from engine import (
    DEFAULT_EDGE_EN_VOICE,
    DEFAULT_KOKORO_VOICE,
    EDGE_VOICES,
    KOKORO_VOICES,
    sanitize_filename_token,
    synthesize_single_clip,
)

ROOT_DIR = Path(__file__).resolve().parent
UI_DIR = ROOT_DIR / "studio_ui"
CLI_PATH = ROOT_DIR / "cli.py"
DEFAULT_STORYBOARDS_DIR = ROOT_DIR / "storyboards"
DEFAULT_OUTPUT_DIR = ROOT_DIR / "tutorial_output"
PREVIEW_CACHE_DIR = Path(tempfile.gettempdir()) / "tutorial_studio_ui_cache"


@dataclass
class RenderJob:
    id: str
    slug: str
    status: str = "running"  # running | completed | failed | cancelled
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    return_code: int | None = None
    out_dir: str = ""
    logs: list[str] = field(default_factory=list)
    artifacts: list[dict[str, str]] = field(default_factory=list)
    process: subprocess.Popen[str] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


_JOBS: dict[str, RenderJob] = {}
_JOBS_LOCK = threading.Lock()


def _is_allowed_path(candidate: Path, extra_roots: list[Path] | None = None) -> bool:
    resolved = candidate.resolve()
    allowed = [ROOT_DIR.resolve(), Path(tempfile.gettempdir()).resolve(), *(p.resolve() for p in (extra_roots or []))]
    for base in allowed:
        try:
            resolved.relative_to(base)
            return True
        except ValueError:
            continue
    return False


def _collect_artifacts(out_dir: Path, slug: str) -> list[dict[str, str]]:
    if not out_dir.exists():
        return []
    artifacts: list[dict[str, str]] = []
    candidates = [
        ("video_horizontal", out_dir / f"{slug}_1080p.mp4"),
        ("video_vertical", out_dir / f"{slug}_vertical_1080x1920.mp4"),
        ("srt", out_dir / f"{slug}.srt"),
        ("youtube", out_dir / f"{slug}_youtube.txt"),
        ("thumb_horizontal", out_dir / f"{slug}_thumbnail_1280x720.png"),
        ("thumb_vertical", out_dir / f"{slug}_thumbnail_1080x1920.png"),
    ]
    for kind, p in candidates:
        if p.is_file():
            artifacts.append(
                {
                    "kind": kind,
                    "name": p.name,
                    "path": str(p),
                    "size_bytes": str(p.stat().st_size),
                    "url": f"/api/media?path={urllib.parse.quote(str(p))}",
                }
            )
    return artifacts


def _scan_workspace_library() -> dict[str, Any]:
    storyboards: list[dict[str, str]] = []
    if DEFAULT_STORYBOARDS_DIR.exists():
        for p in sorted(DEFAULT_STORYBOARDS_DIR.glob("*.y*ml")):
            storyboards.append({"name": p.name, "path": str(p.resolve())})
        for p in sorted(DEFAULT_STORYBOARDS_DIR.glob("*.json")):
            storyboards.append({"name": p.name, "path": str(p.resolve())})

    renders: list[dict[str, Any]] = []
    if DEFAULT_OUTPUT_DIR.exists():
        for mp4 in sorted(DEFAULT_OUTPUT_DIR.rglob("*.mp4"), key=lambda x: x.stat().st_mtime, reverse=True)[:20]:
            if ".cache" in mp4.parts:
                continue
            renders.append(
                {
                    "name": mp4.name,
                    "path": str(mp4.resolve()),
                    "size_mb": round(mp4.stat().st_size / (1024 * 1024), 2),
                    "url": f"/api/media?path={urllib.parse.quote(str(mp4.resolve()))}",
                }
            )
    return {"storyboards": storyboards, "renders": renders}


def _run_job_thread(job: RenderJob, cmd: list[str], tmp_sb_path: Path | None) -> None:
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        with job.lock:
            job.process = proc

        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.rstrip("\r\n")
            with job.lock:
                job.logs.append(line)

        rc = proc.wait()
        with job.lock:
            job.return_code = rc
            if job.status != "cancelled":
                job.status = "completed" if rc == 0 else "failed"
            job.finished_at = time.time()
            job.artifacts = _collect_artifacts(Path(job.out_dir), job.slug)
    except Exception as exc:
        with job.lock:
            job.logs.append(f"❌ Worker error: {exc}")
            job.status = "failed"
            job.finished_at = time.time()
    finally:
        if tmp_sb_path is not None:
            tmp_sb_path.unlink(missing_ok=True)


class StudioRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _serve_static(self, rel_path: str) -> None:
        clean = "index.html" if rel_path in ("", "/") else rel_path.lstrip("/")
        target = (UI_DIR / clean).resolve()
        if not _is_allowed_path(target) or not target.is_file():
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            return
        mime, _ = mimetypes.guess_type(str(target))
        data = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _serve_media(self, path_str: str) -> None:
        if not path_str:
            self._send_json({"error": "Missing path parameter"}, HTTPStatus.BAD_REQUEST)
            return
        target = Path(path_str).expanduser().resolve()
        extra_dirs = [Path(j.out_dir) for j in _JOBS.values() if j.out_dir]
        if not _is_allowed_path(target, extra_dirs) or not target.is_file():
            self._send_json({"error": "File not found or forbidden"}, HTTPStatus.NOT_FOUND)
            return

        mime, _ = mimetypes.guess_type(str(target))
        file_size = target.stat().st_size
        range_hdr = self.headers.get("Range")

        if range_hdr:
            m = re.match(r"bytes=(\d+)-(\d*)", range_hdr.strip())
            if m:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else file_size - 1
                end = min(end, file_size - 1)
                if start <= end < file_size:
                    chunk_len = end - start + 1
                    self.send_response(HTTPStatus.PARTIAL_CONTENT)
                    self.send_header("Content-Type", mime or "application/octet-stream")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                    self.send_header("Content-Length", str(chunk_len))
                    self.end_headers()
                    with target.open("rb") as fh:
                        fh.seek(start)
                        self.wfile.write(fh.read(chunk_len))
                    return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(file_size))
        self.end_headers()
        with target.open("rb") as fh:
            while buf := fh.read(65536):
                self.wfile.write(buf)

    def _serve_job_events(self, job_id: str) -> None:
        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
        if job is None:
            self._send_json({"error": "Job not found"}, HTTPStatus.NOT_FOUND)
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        sent_idx = 0
        try:
            while True:
                with job.lock:
                    new_lines = job.logs[sent_idx:]
                    sent_idx += len(new_lines)
                    status = job.status
                    artifacts = list(job.artifacts)
                    rc = job.return_code

                for line in new_lines:
                    payload = json.dumps({"type": "log", "line": line})
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()

                if status != "running":
                    done_payload = json.dumps(
                        {
                            "type": "status",
                            "status": status,
                            "return_code": rc,
                            "artifacts": artifacts,
                        }
                    )
                    self.wfile.write(f"data: {done_payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    break

                time.sleep(0.25)
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        path = parsed.path

        if path in ("/", "/index.html", "/app.js", "/styles.css"):
            self._serve_static(path)
            return
        if path == "/api/health":
            self._send_json({"ok": True, "root": str(ROOT_DIR)})
            return
        if path == "/api/voices":
            self._send_json(
                {
                    "kokoro": [{"id": vid, "label": desc} for vid, desc in KOKORO_VOICES],
                    "edge": [{"id": vid, "label": desc} for vid, desc in EDGE_VOICES],
                    "qwen3": [{"id": "indian_female", "label": "Qwen3 VoiceDesign (Apple Silicon MLX)"}],
                }
            )
            return
        if path == "/api/storyboards":
            self._send_json(_scan_workspace_library())
            return
        if path == "/api/storyboard":
            raw_path = (qs.get("path") or [""])[0]
            if not raw_path:
                self._send_json({"error": "Missing path"}, HTTPStatus.BAD_REQUEST)
                return
            sb_file = Path(raw_path).expanduser().resolve()
            if not _is_allowed_path(sb_file) or not sb_file.is_file():
                self._send_json({"error": "Storyboard not found"}, HTTPStatus.NOT_FOUND)
                return
            raw_text = sb_file.read_text(encoding="utf-8")
            parsed_sb = json.loads(raw_text) if sb_file.suffix.lower() == ".json" else yaml.safe_load(raw_text)
            self._send_json({"path": str(sb_file), "raw_yaml": raw_text, "parsed": parsed_sb})
            return
        if path == "/api/media":
            self._serve_media((qs.get("path") or [""])[0])
            return
        if path == "/api/jobs":
            with _JOBS_LOCK:
                items = [
                    {
                        "id": j.id,
                        "slug": j.slug,
                        "status": j.status,
                        "created_at": j.created_at,
                        "finished_at": j.finished_at,
                        "artifacts": j.artifacts,
                    }
                    for j in sorted(_JOBS.values(), key=lambda x: x.created_at, reverse=True)
                ]
            self._send_json({"jobs": items})
            return
        if path.startswith("/api/jobs/") and path.endswith("/events"):
            job_id = path.split("/")[3]
            self._serve_job_events(job_id)
            return
        if path.startswith("/api/jobs/"):
            job_id = path.split("/")[3]
            with _JOBS_LOCK:
                job = _JOBS.get(job_id)
            if job is None:
                self._send_json({"error": "Job not found"}, HTTPStatus.NOT_FOUND)
                return
            with job.lock:
                self._send_json(
                    {
                        "id": job.id,
                        "slug": job.slug,
                        "status": job.status,
                        "return_code": job.return_code,
                        "out_dir": job.out_dir,
                        "logs": list(job.logs),
                        "artifacts": list(job.artifacts),
                    }
                )
            return

        self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json({"error": f"Invalid JSON: {exc}"}, HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/storyboard/save":
            raw_path = str(body.get("path") or "").strip()
            raw_yaml = str(body.get("raw_yaml") or "")
            if not raw_path or not raw_yaml.strip():
                self._send_json({"error": "path and raw_yaml are required"}, HTTPStatus.BAD_REQUEST)
                return
            target = Path(raw_path).expanduser()
            if not target.is_absolute():
                target = DEFAULT_STORYBOARDS_DIR / target
            target = target.resolve()
            if not _is_allowed_path(target):
                self._send_json({"error": "Target path outside workspace"}, HTTPStatus.FORBIDDEN)
                return
            try:
                parsed_sb = yaml.safe_load(raw_yaml)
            except Exception as exc:
                self._send_json({"error": f"Invalid YAML: {exc}"}, HTTPStatus.BAD_REQUEST)
                return
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(raw_yaml, encoding="utf-8")
            self._send_json({"ok": True, "path": str(target), "parsed": parsed_sb})
            return

        if path == "/api/draft":
            url = str(body.get("url") or "").strip()
            if not url:
                self._send_json({"error": "url is required"}, HTTPStatus.BAD_REQUEST)
                return
            if not url.startswith(("http://", "https://")):
                url = f"https://{url}"
            try:
                from cli import _scrape_url_for_draft  # local import to avoid circularity at startup

                scraped = _scrape_url_for_draft(url)
                up = urllib.parse.urlparse(url)
                host = (up.hostname or "product").replace("www.", "")
                slug = sanitize_filename_token(str(body.get("slug") or host.split(".")[0]), "product_demo")
                brand_name = (
                    str(body.get("brand_name") or "").strip()
                    or scraped["title"].split("—")[0].split("|")[0].split("-")[0].strip()
                    or host
                )[:48]
                tagline = (scraped["metaDesc"] or "Product Walkthrough")[:90]
                headline = (scraped["h1"] or scraped["title"] or brand_name)[:90]

                scenes_yaml: list[dict[str, Any]] = [
                    {
                        "id": "01_overview",
                        "chapter_num": "01",
                        "title": "Platform Overview",
                        "subtitle": headline[:52],
                        "post_pause_sec": 0.5,
                        "narration": f"Welcome to {brand_name}. {headline.rstrip('.')}.",
                        "steps": [
                            {"goto": "/"},
                            {"highlight": {"selector": "h1" if scraped["h1"] else "body", "hold": 1.1}},
                        ],
                    }
                ]
                for idx, sec in enumerate(scraped.get("sections") or [], start=2):
                    sec_title = sec["text"][:44]
                    steps: list[dict[str, Any]] = []
                    if sec.get("y", 0) > 180:
                        steps.append({"scroll": min(900, sec["y"])})
                    steps.append({"highlight": {"selector": sec["selector"], "hold": 1.0}})
                    scenes_yaml.append(
                        {
                            "id": f"{idx:02d}_{sanitize_filename_token(sec_title.lower(), 'section')[:22]}",
                            "chapter_num": f"{idx:02d}",
                            "title": sec_title,
                            "subtitle": brand_name,
                            "post_pause_sec": 0.45,
                            "narration": f"Next, explore {sec_title} — built to streamline your core workflow.",
                            "steps": steps,
                        }
                    )

                storyboard = {
                    "slug": slug,
                    "base_url": f"{up.scheme}://{up.netloc}",
                    "output_dir": str(DEFAULT_OUTPUT_DIR / slug),
                    "renderer": str(body.get("renderer") or "playwright"),
                    "orientation": str(body.get("orientation") or "both"),
                    "fail_on_api_error": True,
                    "api_error_pattern": "/api/",
                    "brand": {
                        "name": brand_name,
                        "tagline": tagline,
                        "logo_letter": brand_name[0].upper(),
                        "accent_color": scraped["accent"],
                        "accent_dark": scraped["accent"],
                        "website": f"{up.scheme}://{up.netloc}",
                    },
                    "audio": {
                        "provider": "kokoro",
                        "voice": DEFAULT_KOKORO_VOICE,
                        "speed": 1.0,
                    },
                    "intro": {
                        "eyebrow": "Product Walkthrough",
                        "title": brand_name,
                        "subtitle": tagline,
                        "pills": ["Live Demo", "1080p"],
                        "narration": f"Meet {brand_name}. Here is a quick walkthrough of what you can do.",
                    },
                    "outro": {
                        "eyebrow": "Get Started",
                        "title": f"Explore {brand_name}",
                        "subtitle": f"Visit {host} to learn more.",
                        "pills": [host],
                        "narration": f"Thanks for watching. Visit {host} to get started today.",
                    },
                    "scenes": scenes_yaml,
                }
                raw_yaml = yaml.safe_dump(storyboard, sort_keys=False, allow_unicode=True)
                self._send_json({"ok": True, "raw_yaml": raw_yaml, "parsed": storyboard})
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/tts/preview":
            text = str(body.get("text") or "").strip()
            provider = str(body.get("provider") or "kokoro")
            voice = str(body.get("voice") or (DEFAULT_KOKORO_VOICE if provider == "kokoro" else DEFAULT_EDGE_EN_VOICE))
            speed = float(body.get("speed") or 1.0)
            if not text:
                self._send_json({"error": "text is required"}, HTTPStatus.BAD_REQUEST)
                return
            PREVIEW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            key = hashlib.sha256(f"{provider}|{voice}|{speed}|{text}".encode()).hexdigest()[:12]
            out_mp3 = PREVIEW_CACHE_DIR / f"preview_{provider}_{key}.mp3"
            try:
                if not out_mp3.exists():
                    synthesize_single_clip(
                        text,
                        out_mp3,
                        provider=provider,
                        voice=voice,
                        speed=speed,
                        master=True,
                    )
                self._send_json(
                    {
                        "ok": True,
                        "audio_url": f"/api/media?path={urllib.parse.quote(str(out_mp3))}",
                    }
                )
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/render":
            raw_yaml = str(body.get("raw_yaml") or "").strip()
            sb_path_str = str(body.get("storyboard_path") or "").strip()
            if not raw_yaml and not sb_path_str:
                self._send_json({"error": "raw_yaml or storyboard_path is required"}, HTTPStatus.BAD_REQUEST)
                return

            tmp_sb: Path | None = None
            try:
                if raw_yaml:
                    cfg = yaml.safe_load(raw_yaml)
                    if not isinstance(cfg, dict):
                        raise ValueError("Storyboard must be a YAML object")
                    slug = sanitize_filename_token(str(body.get("slug") or cfg.get("slug") or "studio_demo"), "studio_demo")
                    PREVIEW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                    tmp_sb = PREVIEW_CACHE_DIR / f"job_{uuid.uuid4().hex[:8]}.yaml"
                    tmp_sb.write_text(raw_yaml, encoding="utf-8")
                    target_sb = tmp_sb
                else:
                    target_sb = Path(sb_path_str).expanduser().resolve()
                    cfg = yaml.safe_load(target_sb.read_text(encoding="utf-8"))
                    slug = sanitize_filename_token(str(body.get("slug") or cfg.get("slug") or target_sb.stem), "studio_demo")
            except Exception as exc:
                if tmp_sb is not None:
                    tmp_sb.unlink(missing_ok=True)
                self._send_json({"error": f"Invalid storyboard: {exc}"}, HTTPStatus.BAD_REQUEST)
                return

            out_dir = Path(str(body.get("out_dir") or (DEFAULT_OUTPUT_DIR / slug))).expanduser().resolve()
            out_dir.mkdir(parents=True, exist_ok=True)

            cmd = [
                sys.executable,
                str(CLI_PATH),
                "build",
                str(target_sb),
                "--slug",
                slug,
                "--out-dir",
                str(out_dir),
            ]
            for flag, key in (
                ("--renderer", "renderer"),
                ("--orientation", "orientation"),
                ("--provider", "provider"),
                ("--voice", "voice"),
                ("--base-url", "base_url"),
            ):
                val = str(body.get(key) or "").strip()
                if val:
                    cmd.extend([flag, val])
            if body.get("burn_captions"):
                cmd.append("--burn-captions")
                cap_style = str(body.get("caption_style") or "").strip().lower()
                if cap_style in ("pill", "karaoke"):
                    cmd.extend(["--caption-style", cap_style])
            if body.get("skip_qa"):
                cmd.append("--skip-qa")

            job_id = uuid.uuid4().hex[:10]
            job = RenderJob(id=job_id, slug=slug, out_dir=str(out_dir))
            with _JOBS_LOCK:
                _JOBS[job_id] = job

            t = threading.Thread(target=_run_job_thread, args=(job, cmd, tmp_sb), daemon=True)
            t.start()

            self._send_json({"ok": True, "job_id": job_id, "slug": slug, "out_dir": str(out_dir)})
            return

        if path.startswith("/api/jobs/") and path.endswith("/cancel"):
            job_id = path.split("/")[3]
            with _JOBS_LOCK:
                job = _JOBS.get(job_id)
            if job is None:
                self._send_json({"error": "Job not found"}, HTTPStatus.NOT_FOUND)
                return
            with job.lock:
                job.status = "cancelled"
                if job.process and job.process.poll() is None:
                    job.process.terminate()
                job.logs.append("🛑 Render cancelled by user.")
            self._send_json({"ok": True})
            return

        self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)


def start_server(host: str = "127.0.0.1", port: int = 4190) -> ThreadingHTTPServer:
    class _ReuseThreadingServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return _ReuseThreadingServer((host, port), StudioRequestHandler)
