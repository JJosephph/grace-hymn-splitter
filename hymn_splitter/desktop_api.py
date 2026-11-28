from __future__ import annotations

import base64
import io
import json
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from .service import (
    APP_DIR,
    DEFAULT_OUTPUT_DIR,
    build_from_source,
    current_version,
)
from .update import (
    Release,
    check_for_updates,
    download_installer,
    installed_target,
    launch_installer,
)


def _file_uri(path: str | Path) -> str:
    return Path(path).resolve().as_uri()


def _thumbnail_data_uri(path: str | Path, max_size: int = 1200) -> str:
    """Return a compact browser-safe preview without exposing local file URLs."""
    source = Path(path).resolve()
    if not source.is_file():
        return ""

    try:
        size = max(256, min(2048, int(max_size or 1200)))
    except (TypeError, ValueError):
        size = 1200

    try:
        with Image.open(source) as image:
            image = ImageOps.exif_transpose(image)
            image.thumbnail((size, size), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            if image.mode in {"RGBA", "LA"} or (
                image.mode == "P" and "transparency" in image.info
            ):
                image.convert("RGBA").save(buffer, format="PNG", optimize=True)
                mime_type = "image/png"
            else:
                image.convert("RGB").save(
                    buffer,
                    format="JPEG",
                    quality=82,
                    optimize=True,
                )
                mime_type = "image/jpeg"
    except Exception:
        return ""

    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


class DesktopApi:
    """Small js_api surface used by the pywebview window."""

    def __init__(self) -> None:
        self._window: Any = None
        self._lock = threading.RLock()
        self._drop_handler_installed = False
        self._release: Release | None = None
        self._update: dict[str, Any] = {"status": "idle", "progress": 0}
        self._job: dict[str, Any] = {
            "status": "idle",
            "message": "等待制作",
            "progress": 0,
            "logs": [],
            "result": {},
            "error": "",
        }

    def attach_window(self, window: Any) -> None:
        self._window = window

    def install_drop_handler(self) -> None:
        """Bridge native WebView2 drops to the React upload panel."""

        if self._window is None or self._drop_handler_installed:
            return

        def attach() -> None:
            from webview.dom import DOMEventHandler

            for _ in range(30):
                try:
                    body = self._window.dom.body
                    if body is not None:
                        # Attach to the stable body node. The upload panel can
                        # be replaced during React renders; a listener on the
                        # old section would silently stop receiving drops.
                        body.on(
                            "drop",
                            DOMEventHandler(
                                self._handle_native_drop,
                                prevent_default=True,
                            ),
                        )
                        self._drop_handler_installed = True
                        return
                except Exception:
                    pass
                time.sleep(0.1)

        threading.Thread(target=attach, daemon=True).start()

    # ---------- bootstrap and dialogs ----------
    def get_bootstrap(self) -> dict[str, Any]:
        settings = self._load_settings()
        saved_output_root = str(settings.get("output_root") or "").strip()
        output_root = (
            saved_output_root
            if settings.get("output_root_custom") and saved_output_root
            else str(DEFAULT_OUTPUT_DIR)
        )
        return {
            "ok": True,
            "version": current_version(),
            "default_output_root": str(Path(output_root).resolve()),
            "settings": settings,
            "project_dir": str(APP_DIR),
            "brand": {
                "name": "恩典歌谱转换PPT大图",
                "subtitle": "恩典简谱分段转换",
                "tagline": "让每一段诗歌，在屏幕上清清楚楚。",
                "developer": "WangYufan",
                "developer_email": "yufan14710@gmail.com",
                "license": "恩典开源免费软件",
            },
        }

    def choose_image(self) -> dict[str, Any]:
        try:
            path = self._dialog(
                "open",
                allow_multiple=False,
                file_types=(
                    "歌谱图片 (*.png;*.jpg;*.jpeg;*.webp;*.bmp)",
                    "所有文件 (*.*)",
                ),
            )
            name = Path(path).name if path else ""
            return {
                "ok": True,
                "path": path or "",
                "url": _thumbnail_data_uri(path, 960) if path else "",
                "name": name,
            }
        except Exception as error:
            return {"ok": False, "error": str(error)}

    def choose_output_dir(self) -> dict[str, Any]:
        try:
            path = self._dialog("folder")
            return {"ok": True, "path": path or ""}
        except Exception as error:
            return {"ok": False, "error": str(error)}

    def on_drop(self, event: Any) -> dict[str, Any]:
        try:
            files = ((event or {}).get("dataTransfer") or {}).get("files") or []
            if not files:
                return {
                    "ok": False,
                    "error": "没有读取到拖入的图片。请点击“选择图片”重试。",
                }
            path = self._resolve_drop_path(files[0])
            if path is None:
                return {"ok": False, "error": "无法读取拖入图片的路径。"}
            if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
                return {"ok": False, "error": "请拖入 PNG、JPG、JPEG、WEBP 或 BMP 歌谱图片。"}
            return {
                "ok": True,
                "path": str(path),
                "url": _thumbnail_data_uri(path, 960),
                "name": path.name,
            }
        except Exception as error:
            return {"ok": False, "error": str(error)}

    def _handle_native_drop(self, event: Any) -> None:
        response = self.on_drop(event)
        if response.get("ok"):
            payload = {
                "ok": True,
                "path": response.get("path", ""),
                "name": response.get("name", ""),
            }
        else:
            payload = {
                "ok": False,
                "error": response.get("error", "无法读取拖入的图片。"),
            }

        if self._window is None:
            return
        try:
            script = (
                "window.__graceHandleNativeDrop && "
                "window.__graceHandleNativeDrop("
                f"{json.dumps(payload, ensure_ascii=False)}"
                ");"
            )
            self._window.evaluate_js(script)
        except Exception:
            pass

    def get_thumbnail(
        self,
        path: str,
        max_size: int = 1200,
    ) -> dict[str, Any]:
        try:
            url = _thumbnail_data_uri(path, max_size)
            if not url:
                return {"ok": False, "error": "无法读取图片预览。"}
            return {"ok": True, "url": url}
        except Exception as error:
            return {"ok": False, "error": str(error)}

    # ---------- build ----------
    def start_build(
        self,
        source_path: str,
        song_number: str = "",
        song_title: str = "",
        output_root: str = "",
        bold_mode: str = "none",
        keep_metadata_first_page: bool = True,
        make_chorus_page: bool = True,
        line_spacing: str = "normal",
        include_chorus_on_verse_pages: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._job.get("status") == "running":
                return {"ok": False, "error": "正在制作，请稍等片刻。"}
            if self._update["status"] in {"downloading", "installing"}:
                return {"ok": False, "error": "正在更新，请稍等片刻。"}
            self._job = {
                "status": "running",
                "message": "正在读取歌谱…",
                "progress": 8,
                "logs": [
                    self._log_line("准备开始", "读取图片和页面结构"),
                ],
                "result": {},
                "error": "",
            }
        worker = threading.Thread(
            target=self._run_build,
            args=(
                source_path,
                song_number,
                song_title,
                output_root,
                bold_mode,
                bool(keep_metadata_first_page),
                bool(make_chorus_page),
                line_spacing,
                include_chorus_on_verse_pages,
            ),
            daemon=True,
        )
        worker.start()
        return {"ok": True}

    def _run_build(
        self,
        source_path: str,
        song_number: str,
        song_title: str,
        output_root: str,
        bold_mode: str,
        keep_metadata_first_page: bool,
        make_chorus_page: bool,
        line_spacing: str,
        include_chorus_on_verse_pages: bool | None,
    ) -> None:
        try:
            self._set_job(message="正在识别乐谱行…", progress=28)
            result = build_from_source(
                source_path,
                output_root=output_root or None,
                song_number=song_number,
                song_title=song_title,
                bold_mode=bold_mode,
                keep_metadata_first_page=keep_metadata_first_page,
                make_chorus_page=make_chorus_page,
                line_spacing=line_spacing,
                include_chorus_on_verse_pages=include_chorus_on_verse_pages,
            )
            previews = [
                {
                    "name": Path(path).name,
                    "path": path,
                    "url": "",
                }
                for path in result.get("outputs", [])
            ]
            public_result = {
                key: value
                for key, value in result.items()
                if key not in {"config"}
            }
            public_result["previews"] = previews
            saved_output_root = output_root or str(Path(public_result["output_dir"]).parent)
            try:
                output_root_is_custom = (
                    Path(saved_output_root).expanduser().resolve()
                    != DEFAULT_OUTPUT_DIR.resolve()
                )
            except Exception:
                output_root_is_custom = True
            self._save_settings(
                {
                    "output_root": saved_output_root,
                    "output_root_custom": output_root_is_custom,
                    "bold_mode": bold_mode,
                    "keep_metadata_first_page": keep_metadata_first_page,
                    "make_chorus_page": make_chorus_page,
                    "include_chorus_on_verse_pages": include_chorus_on_verse_pages,
                    "line_spacing": line_spacing,
                }
            )
            self._append_log(
                "生成完成",
                f"共生成 {public_result.get('count', len(previews))} 张分段大图",
            )
            self._set_job(
                status="completed",
                message=f"制作完成，共 {public_result.get('count', len(previews))} 张图。",
                progress=100,
                result=public_result,
            )
        except Exception as error:
            message = str(error)
            self._append_log("出错了", message)
            self._set_job(
                status="failed",
                message="制作没有完成。",
                progress=100,
                error=message,
            )

    def get_job_state(self) -> dict[str, Any]:
        with self._lock:
            return {"ok": True, "job": dict(self._job)}

    # ---------- external actions ----------
    def open_path(self, path: str) -> dict[str, Any]:
        try:
            target = Path(path).resolve()
            if not target.exists():
                return {"ok": False, "error": "文件或目录不存在。"}
            os.startfile(str(target))
            return {"ok": True}
        except Exception as error:
            return {"ok": False, "error": str(error)}

    def check_updates(self) -> dict[str, Any]:
        with self._lock:
            if self._update["status"] in {"checking", "downloading", "installing"}:
                return {"ok": False, "error": "更新正在进行。"}
            self._update = {"status": "checking", "progress": 0}
            self._release = None
        release = None
        try:
            response, release = check_for_updates()
        finally:
            with self._lock:
                self._release = release
                self._update["status"] = "idle"
        return response

    def start_update(self) -> dict[str, Any]:
        with self._lock:
            if self._update["status"] in {"checking", "downloading", "installing"}:
                return {"ok": False, "error": "更新正在进行。"}
            if self._job["status"] == "running":
                return {"ok": False, "error": "请等歌谱制作完成后再更新。"}
            release = self._release
            if release is None or self._window is None:
                return {"ok": False, "error": "请先检查更新。"}
            try:
                target, scope = installed_target()
            except ValueError as error:
                return {"ok": False, "error": str(error)}
            self._update = {"status": "downloading", "progress": 0}
        threading.Thread(
            target=self._run_update, args=(release, target, scope), daemon=True,
        ).start()
        return {"ok": True}

    def get_update_state(self) -> dict[str, Any]:
        with self._lock:
            return {"ok": True, "update": dict(self._update)}

    def _run_update(self, release: Release, target: Path, scope: str) -> None:
        directory = None

        def progress(received: int, total: int) -> None:
            with self._lock:
                self._update["progress"] = min(99, received * 100 // total)

        try:
            directory = Path(tempfile.mkdtemp(prefix="grace-hymn-update-"))
            installer = download_installer(release, directory, progress)
            launch_installer(installer, target, scope)
        except Exception as error:
            if directory is not None:
                shutil.rmtree(directory, ignore_errors=True)
            with self._lock:
                self._update.update(status="failed", error=f"更新失败：{error}")
            return
        with self._lock:
            self._update.update(status="installing", progress=100)
        self._window.destroy()

    def save_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        try:
            self._save_settings(values or {})
            return {"ok": True, "settings": self._load_settings()}
        except Exception as error:
            return {"ok": False, "error": str(error)}

    # ---------- internals ----------
    def _dialog(self, dialog_type: str, **kwargs: Any) -> str:
        if self._window is None:
            return ""
        if dialog_type == "folder":
            result = self._window.create_file_dialog(20)
        else:
            result = self._window.create_file_dialog(10, **kwargs)
        if not result:
            return ""
        if isinstance(result, (list, tuple)):
            return str(result[0])
        return str(result)

    @staticmethod
    def _resolve_drop_path(file_info: Any) -> Path | None:
        if isinstance(file_info, str):
            candidate = Path(file_info)
            return candidate.resolve() if candidate.is_file() else None
        raw_path = str(
            (file_info or {}).get("pywebviewFullPath")
            or (file_info or {}).get("path")
            or (file_info or {}).get("name")
            or ""
        ).strip()
        if not raw_path:
            return None
        candidate = Path(raw_path)
        if candidate.is_file():
            return candidate.resolve()
        expected_name = candidate.name
        try:
            from webview.dom import _dnd_state

            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                for item in list(_dnd_state.get("paths", [])):
                    if not isinstance(item, (list, tuple)) or len(item) < 2:
                        continue
                    full_path = Path(str(item[1]))
                    if full_path.name != expected_name:
                        continue
                    _dnd_state["paths"].remove(item)
                    if full_path.is_file():
                        return full_path.resolve()
                time.sleep(0.05)
        except Exception:
            pass
        return None

    @staticmethod
    def _log_line(title: str, message: str) -> dict[str, str]:
        return {
            "time": time.strftime("%H:%M:%S"),
            "title": title,
            "message": message,
        }

    def _append_log(self, title: str, message: str) -> None:
        with self._lock:
            logs = list(self._job.get("logs", []))
            logs.append(self._log_line(title, message))
            self._job["logs"] = logs[-200:]

    def _set_job(self, **values: Any) -> None:
        with self._lock:
            self._job.update(values)

    @staticmethod
    def _settings_path() -> Path:
        base = Path(os.environ.get("APPDATA") or Path.home()) / "GraceHymnSplitter"
        return base / "settings.json"

    def _load_settings(self) -> dict[str, Any]:
        path = self._settings_path()
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_settings(self, values: dict[str, Any]) -> None:
        path = self._settings_path()
        current = self._load_settings()
        allowed = {
            "output_root",
            "output_root_custom",
            "bold_mode",
            "keep_metadata_first_page",
            "make_chorus_page",
            "include_chorus_on_verse_pages",
            "line_spacing",
        }
        for key, value in (values or {}).items():
            if key in allowed:
                current[key] = value
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(current, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
