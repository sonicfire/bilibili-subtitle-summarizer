"""音频下载与语音转文字（ASR）模块。

支持：
1. 音频下载：优先 B 站 DASH 音频流直下（精确匹配分P且进度准确），失败时回退 yt-dlp；统一经 ffmpeg 转为 16kHz 单声道 mp3。
2. 语音转文字：
   - 本地 faster-whisper（自动检测 CUDA 并在缺少 cuDNN/cuBLAS 时平滑降级至 CPU int8，带实时进度与片段预览）
   - 云端 OpenAI 兼容 ASR API（Groq / 硅基流动 / OpenAI 等，超大音频自动分片转写合并）
3. 后台任务管理：支持进度轮询与任务取消。
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx
from openai import OpenAI

from bilibili_client import BilibiliClient, USER_AGENT, VideoInfo, parse_cookie_string
from config import TEMP_DIR, load_config


class TranscribeCancelled(Exception):
    """用户取消转写任务。"""


class TranscribeError(Exception):
    """音频下载或转写异常。"""


@dataclass
class TranscribeTask:
    task_id: str
    raw_input: str
    page: int | None
    status: str = "queued"  # queued / downloading / loading_model / transcribing / done / error / cancelled
    progress: float = 0.0
    message: str = "正在准备任务..."
    video: dict[str, Any] | None = None
    segments: list[dict[str, Any]] = field(default_factory=list)
    live_segments: list[dict[str, Any]] = field(default_factory=list)
    source: str = ""
    error: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "progress": round(self.progress, 1),
            "message": self.message,
            "video": self.video,
            "segments": self.segments if self.status == "done" else [],
            "live_segments": self.live_segments[-8:],
            "segment_count": len(self.segments) if self.status == "done" else len(self.live_segments),
            "source": self.source,
            "error": self.error,
        }


# 全局模型缓存，避免重复加载权重
_MODEL_LOCK = threading.Lock()
_CACHED_MODEL_KEY: tuple[str, str, str] | None = None
_CACHED_MODEL: Any = None


def check_runtime_capabilities() -> dict[str, Any]:
    """检测本机 ffmpeg / yt-dlp / faster-whisper / CUDA 可用性。"""
    ffmpeg_path = shutil.which("ffmpeg")
    ytdlp_path = shutil.which("yt-dlp")
    has_faster_whisper = importlib.util.find_spec("faster_whisper") is not None
    cuda_available = False

    try:
        import ctranslate2
        cuda_available = ctranslate2.get_cuda_device_count() > 0
    except Exception:
        pass

    return {
        "ffmpeg": bool(ffmpeg_path),
        "yt_dlp": bool(ytdlp_path),
        "faster_whisper": has_faster_whisper,
        "cuda_available": cuda_available,
    }


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event and cancel_event.is_set():
        raise TranscribeCancelled("任务已取消")


def _get_audio_duration(audio_path: Path) -> float:
    """使用 ffprobe 获取音频时长（秒）。"""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0.0
    try:
        out = subprocess.check_output(
            [
                ffprobe,
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(audio_path),
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15,
        ).strip()
        return float(out)
    except Exception:
        return 0.0


def _convert_to_mp3(input_path: Path, output_path: Path, cancel_event: threading.Event | None = None) -> Path:
    """使用 ffmpeg 将任意音视频转为 16kHz 单声道 64kbps mp3。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise TranscribeError("未检测到 ffmpeg，请先安装 ffmpeg 并加入系统 PATH。")

    cmd = [
        ffmpeg,
        "-y",
        "-i", str(input_path),
        "-vn",
        "-ac", "1",
        "-ar", "16000",
        "-b:a", "64k",
        str(output_path),
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    while proc.poll() is None:
        if cancel_event and cancel_event.is_set():
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise TranscribeCancelled("任务已取消")
        time.sleep(0.15)

    if proc.returncode != 0 or not output_path.exists():
        err_tail = (proc.stderr.read() if proc.stderr else "")[-400:]
        raise TranscribeError(f"ffmpeg 音频转码失败：{err_tail}")
    return output_path


def _write_netscape_cookies(cookie_str: str, dest: Path) -> Path:
    """将 Cookie 字符串转为 yt-dlp 可读的 Netscape cookies.txt。"""
    cookies = parse_cookie_string(cookie_str)
    lines = ["# Netscape HTTP Cookie File"]
    expire = str(int(time.time()) + 86400 * 30)
    for k, v in cookies.items():
        lines.append(f".bilibili.com\tTRUE\t/\tFALSE\t{expire}\t{k}\t{v}")
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dest


def download_bilibili_audio(
    bili_client: BilibiliClient,
    video: VideoInfo,
    work_dir: Path,
    cookie_str: str = "",
    on_progress: Callable[[float, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    """下载 B 站视频音频并转为 16kHz mp3。优先 DASH 音频流，失败回退 yt-dlp。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    mp3_path = work_dir / f"{video.bvid}_p{video.page}.mp3"

    # 方案 A：B 站 DASH 音频流直下（优先官方 UPOS CDN，自动切换备用线路）
    dash_error: str | None = None
    try:
        if on_progress:
            on_progress(5.0, "正在解析 B 站音频流...")
        audio_urls = bili_client.get_dash_audio_urls(video.bvid, video.cid)
        raw_path = work_dir / f"{video.bvid}_p{video.page}_raw.m4s"

        headers = {
            "User-Agent": USER_AGENT,
            "Referer": video.url,
            "Origin": "https://www.bilibili.com",
        }
        download_ok = False
        url_errors: list[str] = []
        with httpx.Client(
            timeout=httpx.Timeout(15.0, read=120.0),
            follow_redirects=True,
            cookies=bili_client.cookies or None,
        ) as client:
            for url_idx, audio_url in enumerate(audio_urls[:6]):
                _check_cancel(cancel_event)
                try:
                    with client.stream("GET", audio_url, headers=headers) as resp:
                        resp.raise_for_status()
                        total = int(resp.headers.get("content-length") or 0)
                        downloaded = 0
                        with raw_path.open("wb") as f:
                            for chunk in resp.iter_bytes(chunk_size=131072):
                                _check_cancel(cancel_event)
                                if not chunk:
                                    continue
                                f.write(chunk)
                                downloaded += len(chunk)
                                if on_progress and total > 0:
                                    pct = 5.0 + min(1.0, downloaded / total) * 25.0
                                    mb_done = downloaded / (1024 * 1024)
                                    mb_total = total / (1024 * 1024)
                                    on_progress(pct, f"正在下载音频... {mb_done:.1f} / {mb_total:.1f} MB")
                    if raw_path.exists() and raw_path.stat().st_size > 1024:
                        download_ok = True
                        break
                except TranscribeCancelled:
                    raise
                except Exception as exc:
                    url_errors.append(f"线路{url_idx + 1}: {exc}")
                    raw_path.unlink(missing_ok=True)
                    continue

        if not download_ok:
            raise TranscribeError("; ".join(url_errors[:3]) or "所有音频线路均下载失败")

        _check_cancel(cancel_event)
        if on_progress:
            on_progress(32.0, "正在使用 ffmpeg 转换音频格式...")
        _convert_to_mp3(raw_path, mp3_path, cancel_event=cancel_event)
        raw_path.unlink(missing_ok=True)
        return mp3_path
    except TranscribeCancelled:
        raise
    except Exception as exc:
        dash_error = str(exc)

    # 方案 B：回退 yt-dlp
    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        raise TranscribeError(f"DASH 音频下载失败（{dash_error}），且未检测到 yt-dlp 可供回退。")

    if on_progress:
        on_progress(10.0, "正在切换 yt-dlp 下载音频...")

    out_template = str(work_dir / f"{video.bvid}_p{video.page}_ytdlp.%(ext)s")
    cmd = [
        ytdlp,
        "--no-playlist",
        "-f", "bestaudio/best",
        "-x",
        "--audio-format", "mp3",
        "--audio-quality", "64K",
        "--newline",
        "-o", out_template,
    ]
    cookie_file: Path | None = None
    if cookie_str.strip():
        cookie_file = _write_netscape_cookies(cookie_str, work_dir / "cookies.txt")
        cmd.extend(["--cookies", str(cookie_file)])
    cmd.append(video.url)

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        pct_re = re.compile(r"(\d+(?:\.\d+)?)%")
        last_lines: list[str] = []
        assert proc.stdout is not None
        for line in proc.stdout:
            _check_cancel(cancel_event)
            stripped = line.strip()
            if stripped:
                last_lines.append(stripped)
                last_lines = last_lines[-10:]
            m = pct_re.search(stripped)
            if m and on_progress:
                val = float(m.group(1))
                on_progress(10.0 + min(100.0, val) * 0.25, f"yt-dlp 下载音频中... {val:.1f}%")

        rc = proc.wait()
        if rc != 0:
            raise TranscribeError(
                f"音频下载失败（DASH: {dash_error}；yt-dlp: {' | '.join(last_lines[-3:])}）"
            )
    except TranscribeCancelled:
        try:
            proc.terminate()
        except Exception:
            pass
        raise
    finally:
        if cookie_file:
            cookie_file.unlink(missing_ok=True)

    downloaded_files = sorted(work_dir.glob(f"{video.bvid}_p{video.page}_ytdlp.*"))
    if not downloaded_files:
        raise TranscribeError("yt-dlp 执行完成但未找到输出音频文件。")
    src = downloaded_files[0]
    if on_progress:
        on_progress(35.0, "正在规范化音频采样率...")
    _convert_to_mp3(src, mp3_path, cancel_event=cancel_event)
    if src != mp3_path:
        src.unlink(missing_ok=True)
    return mp3_path


def _load_whisper_model(model_size: str, device: str, compute_type: str, hf_endpoint: str) -> Any:
    global _CACHED_MODEL_KEY, _CACHED_MODEL
    if hf_endpoint:
        os.environ["HF_ENDPOINT"] = hf_endpoint
        try:
            import huggingface_hub.constants as hf_const
            hf_const.ENDPOINT = hf_endpoint.rstrip("/")
        except Exception:
            pass

    from faster_whisper import WhisperModel

    key = (model_size, device, compute_type)
    with _MODEL_LOCK:
        if _CACHED_MODEL is not None and _CACHED_MODEL_KEY == key:
            return _CACHED_MODEL
        model = WhisperModel(model_size, device=device, compute_type=compute_type)
        _CACHED_MODEL = model
        _CACHED_MODEL_KEY = key
        return model


def _clear_cached_model() -> None:
    global _CACHED_MODEL_KEY, _CACHED_MODEL
    with _MODEL_LOCK:
        _CACHED_MODEL = None
        _CACHED_MODEL_KEY = None


def transcribe_with_faster_whisper(
    audio_path: Path,
    cfg: dict[str, Any],
    total_duration: float = 0.0,
    on_progress: Callable[[str, float, str], None] | None = None,
    on_segment: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """使用本地 faster-whisper 将音频转写为带时间戳字幕。"""
    model_size = cfg.get("whisper_model") or "small"
    pref_device = (cfg.get("whisper_device") or "auto").lower()
    language = (cfg.get("whisper_language") or "zh").strip()
    hf_endpoint = (cfg.get("hf_endpoint") or "").strip()

    try:
        import ctranslate2
        has_cuda = ctranslate2.get_cuda_device_count() > 0
    except Exception:
        has_cuda = False

    candidates: list[tuple[str, str]]
    if pref_device == "cuda":
        candidates = [("cuda", "float16"), ("cpu", "int8")]
    elif pref_device == "cpu":
        candidates = [("cpu", "int8")]
    else:
        candidates = [("cuda", "float16"), ("cpu", "int8")] if has_cuda else [("cpu", "int8")]

    duration = total_duration or _get_audio_duration(audio_path)
    lang_arg = None if language in ("", "auto") else language
    initial_prompt = (
        "以下是普通话的句子，请使用简体中文并加上标点符号。"
        if lang_arg == "zh"
        else None
    )

    last_error: Exception | None = None
    for idx, (device, compute_type) in enumerate(candidates):
        _check_cancel(cancel_event)
        try:
            if on_progress:
                on_progress(
                    "loading_model",
                    38.0,
                    f"正在加载本地模型 faster-whisper ({model_size}, {device.upper()})，首次使用会自动下载模型...",
                )
            model = _load_whisper_model(model_size, device, compute_type, hf_endpoint)

            if on_progress:
                on_progress("transcribing", 42.0, f"开始语音转文字（{model_size} / {device.upper()}）...")

            seg_iter, info = model.transcribe(
                str(audio_path),
                language=lang_arg,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 500},
                beam_size=5,
                initial_prompt=initial_prompt,
            )
            effective_duration = duration or float(getattr(info, "duration", 0.0) or 0.0)

            segments: list[dict[str, Any]] = []
            for seg in seg_iter:
                _check_cancel(cancel_event)
                text = (seg.text or "").strip()
                if not text:
                    continue
                item = {
                    "index": len(segments) + 1,
                    "start": round(float(seg.start), 3),
                    "end": round(float(seg.end), 3),
                    "text": text,
                }
                segments.append(item)
                if on_segment:
                    on_segment(item)

                if on_progress and effective_duration > 0:
                    ratio = min(1.0, float(seg.end) / effective_duration)
                    pct = 42.0 + ratio * 56.0
                    cur_m, cur_s = divmod(int(seg.end), 60)
                    tot_m, tot_s = divmod(int(effective_duration), 60)
                    on_progress(
                        "transcribing",
                        pct,
                        f"正在转写 {cur_m:02d}:{cur_s:02d} / {tot_m:02d}:{tot_s:02d}（已识别 {len(segments)} 句）",
                    )

            source_label = f"音频转文字（本地 faster-whisper {model_size} / {device.upper()}）"
            return segments, source_label
        except TranscribeCancelled:
            raise
        except Exception as exc:
            last_error = exc
            if device == "cuda" and idx + 1 < len(candidates):
                _clear_cached_model()
                if on_progress:
                    on_progress(
                        "loading_model",
                        38.0,
                        f"CUDA 运行环境不可用（{exc}），自动切换至 CPU (int8) 模式转写...",
                    )
                continue
            raise TranscribeError(f"本地 faster-whisper 转写失败：{exc}") from exc

    raise TranscribeError(f"本地 faster-whisper 转写失败：{last_error}")


def _split_audio_chunks(audio_path: Path, chunk_dir: Path, chunk_seconds: int = 1080) -> list[Path]:
    """将超过云端 API 大小限制的音频按固定时长切分。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise TranscribeError("音频超过 24MB 需要切分，但未找到 ffmpeg。")
    chunk_dir.mkdir(parents=True, exist_ok=True)
    pattern = str(chunk_dir / "chunk_%03d.mp3")
    subprocess.run(
        [
            ffmpeg, "-y", "-i", str(audio_path),
            "-f", "segment", "-segment_time", str(chunk_seconds),
            "-c", "copy", pattern,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return sorted(chunk_dir.glob("chunk_*.mp3"))


def transcribe_with_cloud_asr(
    audio_path: Path,
    cfg: dict[str, Any],
    on_progress: Callable[[str, float, str], None] | None = None,
    on_segment: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """使用云端 OpenAI 兼容 ASR 接口转写音频。"""
    api_key = (cfg.get("asr_cloud_api_key") or "").strip()
    base_url = (cfg.get("asr_cloud_base_url") or "").strip()
    model = (cfg.get("asr_cloud_model") or "whisper-large-v3-turbo").strip()
    language = (cfg.get("whisper_language") or "zh").strip()

    if not api_key or not base_url:
        raise TranscribeError("云端 ASR 接口未配置 API Key 或 Base URL，请在右上角「设置」中填写。")

    client = OpenAI(api_key=api_key, base_url=base_url, timeout=180.0)
    size_mb = audio_path.stat().st_size / (1024 * 1024)

    if size_mb > 23.0:
        chunks = _split_audio_chunks(audio_path, audio_path.parent / "chunks")
    else:
        chunks = [audio_path]

    all_segments: list[dict[str, Any]] = []
    time_offset = 0.0

    for idx, chunk_path in enumerate(chunks):
        _check_cancel(cancel_event)
        chunk_dur = _get_audio_duration(chunk_path)
        if on_progress:
            pct = 42.0 + (idx / max(1, len(chunks))) * 54.0
            on_progress("transcribing", pct, f"正在调用云端 ASR 转写（分段 {idx + 1}/{len(chunks)}）...")

        lang_kwargs: dict[str, Any] = {}
        if language not in ("", "auto"):
            lang_kwargs["language"] = language

        resp_obj: Any = None
        with chunk_path.open("rb") as f:
            try:
                resp_obj = client.audio.transcriptions.create(
                    model=model,
                    file=f,
                    response_format="verbose_json",
                    timestamp_granularities=["segment"],
                    **lang_kwargs,
                )
            except Exception:
                # 某些兼容服务（如硅基流动 SenseVoice）不支持 verbose_json，回退 json
                f.seek(0)
                resp_obj = client.audio.transcriptions.create(
                    model=model,
                    file=f,
                    response_format="json",
                    **lang_kwargs,
                )

        raw_segments = getattr(resp_obj, "segments", None)
        if raw_segments is None and isinstance(resp_obj, dict):
            raw_segments = resp_obj.get("segments")

        if raw_segments:
            for seg in raw_segments:
                text = (seg.get("text") if isinstance(seg, dict) else getattr(seg, "text", "") or "").strip()
                if not text:
                    continue
                start = float(seg.get("start") if isinstance(seg, dict) else getattr(seg, "start", 0.0)) + time_offset
                end = float(seg.get("end") if isinstance(seg, dict) else getattr(seg, "end", 0.0)) + time_offset
                item = {
                    "index": len(all_segments) + 1,
                    "start": round(start, 3),
                    "end": round(end, 3),
                    "text": text,
                }
                all_segments.append(item)
                if on_segment:
                    on_segment(item)
        else:
            full_text = (
                resp_obj.get("text") if isinstance(resp_obj, dict) else getattr(resp_obj, "text", "")
            ) or ""
            sentences = [s.strip() for s in re.split(r"(?<=[。！？!?\n])", full_text) if s.strip()]
            n = max(1, len(sentences))
            step = (chunk_dur / n) if chunk_dur > 0 else 5.0
            for s_idx, sent in enumerate(sentences):
                item = {
                    "index": len(all_segments) + 1,
                    "start": round(time_offset + s_idx * step, 3),
                    "end": round(time_offset + (s_idx + 1) * step, 3),
                    "text": sent,
                }
                all_segments.append(item)
                if on_segment:
                    on_segment(item)

        time_offset += chunk_dur

    source_label = f"音频转文字（云端 ASR {model}）"
    return all_segments, source_label


class TranscribeManager:
    """后台语音转文字任务管理器。"""

    def __init__(self) -> None:
        self._tasks: dict[str, TranscribeTask] = {}
        self._lock = threading.Lock()

    def start_task(self, raw_input: str, page: int | None = None) -> TranscribeTask:
        self._prune_old_tasks()
        task_id = uuid.uuid4().hex[:12]
        task = TranscribeTask(task_id=task_id, raw_input=raw_input, page=page)
        with self._lock:
            self._tasks[task_id] = task

        t = threading.Thread(target=self._run_task, args=(task,), daemon=True)
        t.start()
        return task

    def get_task(self, task_id: str) -> TranscribeTask | None:
        with self._lock:
            return self._tasks.get(task_id)

    def cancel_task(self, task_id: str) -> bool:
        task = self.get_task(task_id)
        if not task:
            return False
        task.cancel_event.set()
        if task.status not in ("done", "error"):
            task.status = "cancelled"
            task.message = "正在取消任务..."
            task.updated_at = time.time()
        return True

    def _prune_old_tasks(self) -> None:
        now = time.time()
        with self._lock:
            expired = [
                tid
                for tid, tk in self._tasks.items()
                if tk.status in ("done", "error", "cancelled") and now - tk.updated_at > 3600
            ]
            for tid in expired:
                del self._tasks[tid]

    def _run_task(self, task: TranscribeTask) -> None:
        work_dir = TEMP_DIR / f"asr_{task.task_id}"
        try:
            cfg = load_config()
            cookie_str = cfg.get("bilibili_cookie", "")
            bili = BilibiliClient(cookie_str=cookie_str)

            task.status = "downloading"
            task.progress = 2.0
            task.message = "正在获取视频信息..."
            task.updated_at = time.time()

            video = bili.get_video_info(task.raw_input, page=task.page)
            task.video = video.to_dict()
            _check_cancel(task.cancel_event)

            def on_dl_progress(pct: float, msg: str) -> None:
                task.status = "downloading"
                task.progress = pct
                task.message = msg
                task.updated_at = time.time()

            audio_path = download_bilibili_audio(
                bili_client=bili,
                video=video,
                work_dir=work_dir,
                cookie_str=cookie_str,
                on_progress=on_dl_progress,
                cancel_event=task.cancel_event,
            )

            def on_asr_progress(status: str, pct: float, msg: str) -> None:
                task.status = status
                task.progress = pct
                task.message = msg
                task.updated_at = time.time()

            def on_segment(seg: dict[str, Any]) -> None:
                task.live_segments.append(seg)
                task.updated_at = time.time()

            asr_mode = (cfg.get("asr_mode") or "local").lower()
            if asr_mode == "cloud":
                segments, source_label = transcribe_with_cloud_asr(
                    audio_path=audio_path,
                    cfg=cfg,
                    on_progress=on_asr_progress,
                    on_segment=on_segment,
                    cancel_event=task.cancel_event,
                )
            else:
                segments, source_label = transcribe_with_faster_whisper(
                    audio_path=audio_path,
                    cfg=cfg,
                    total_duration=float(video.duration),
                    on_progress=on_asr_progress,
                    on_segment=on_segment,
                    cancel_event=task.cancel_event,
                )

            task.segments = segments
            task.source = source_label
            task.status = "done"
            task.progress = 100.0
            task.message = f"转写完成，共识别 {len(segments)} 条字幕。"
            task.updated_at = time.time()
        except TranscribeCancelled:
            task.status = "cancelled"
            task.message = "已取消下载转文字任务。"
            task.updated_at = time.time()
        except Exception as exc:
            task.status = "error"
            task.error = str(exc)
            task.message = f"转写失败：{exc}"
            task.updated_at = time.time()
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)


transcribe_manager = TranscribeManager()
