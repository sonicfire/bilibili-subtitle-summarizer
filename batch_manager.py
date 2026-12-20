"""UP 主全量视频拉取管理器与批量字幕提取 / 下载转文字 / AI 总结保存引擎。"""

from __future__ import annotations

import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bilibili_client import BilibiliClient
from config import TEMP_DIR, load_config
from summarizer import (
    find_existing_bvids,
    generate_summary,
    sanitize_filename,
    save_note,
    write_batch_index,
)
from transcriber import (
    TranscribeCancelled,
    download_bilibili_audio,
    transcribe_with_cloud_asr,
    transcribe_with_faster_whisper,
)


# -------------------- 1. UP 主投稿列表异步拉取任务 --------------------


@dataclass
class UpFetchTask:
    task_id: str
    mid: int
    order: str
    keyword: str
    max_count: int
    status: str = "running"  # running / done / error / cancelled
    fetched: int = 0
    total: int = 0
    message: str = "正在获取 UP 主信息与投稿列表..."
    up_info: dict[str, Any] | None = None
    videos: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    updated_at: float = field(default_factory=time.time)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_dict(self, include_videos: bool = True) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "mid": self.mid,
            "status": self.status,
            "fetched": self.fetched,
            "total": self.total,
            "message": self.message,
            "up_info": self.up_info,
            "videos": self.videos if (include_videos and self.status in ("done", "cancelled")) else [],
            "video_count": len(self.videos),
            "error": self.error,
        }


class UpFetchManager:
    """后台分页拉取 UP 主全部（或前 N 条）投稿视频。"""

    def __init__(self) -> None:
        self._tasks: dict[str, UpFetchTask] = {}
        self._lock = threading.Lock()

    def start(self, mid: int, order: str = "pubdate", keyword: str = "", max_count: int = 0) -> UpFetchTask:
        self._prune()
        task_id = uuid.uuid4().hex[:12]
        task = UpFetchTask(
            task_id=task_id,
            mid=int(mid),
            order=order,
            keyword=keyword,
            max_count=max(0, int(max_count or 0)),
        )
        with self._lock:
            self._tasks[task_id] = task
        threading.Thread(target=self._run, args=(task,), daemon=True).start()
        return task

    def get(self, task_id: str) -> UpFetchTask | None:
        with self._lock:
            return self._tasks.get(task_id)

    def cancel(self, task_id: str) -> bool:
        task = self.get(task_id)
        if not task:
            return False
        task.cancel_event.set()
        return True

    def _prune(self) -> None:
        now = time.time()
        with self._lock:
            expired = [k for k, v in self._tasks.items() if v.status != "running" and now - v.updated_at > 1800]
            for k in expired:
                del self._tasks[k]

    def _run(self, task: UpFetchTask) -> None:
        try:
            cfg = load_config()
            bili = BilibiliClient(cookie_str=cfg.get("bilibili_cookie", ""))
            task.up_info = bili.get_up_info(task.mid)
            task.total = int(task.up_info.get("videos") or 0)
            task.message = f"正在拉取 {task.up_info['uname']} 的视频列表..."
            task.updated_at = time.time()

            def on_prog(fetched: int, total: int) -> None:
                task.fetched = fetched
                task.total = total
                cap_hint = f"（上限 {task.max_count}）" if task.max_count > 0 else ""
                task.message = f"已拉取 {fetched} / {total} 个视频{cap_hint}..."
                task.updated_at = time.time()

            videos, total = bili.fetch_all_up_videos(
                mid=task.mid,
                order=task.order,
                keyword=task.keyword,
                max_count=task.max_count,
                on_progress=on_prog,
                cancel_event=task.cancel_event,
            )
            task.videos = videos
            task.fetched = len(videos)
            task.total = total
            if task.cancel_event.is_set():
                task.status = "cancelled"
                task.message = f"已停止拉取，当前保留已获取的 {len(videos)} 个视频。"
            else:
                task.status = "done"
                task.message = f"拉取完成，共获取 {len(videos)} 个视频（UP 主总投稿 {total}）。"
            task.updated_at = time.time()
        except Exception as exc:
            task.status = "error"
            task.error = str(exc)
            task.message = f"拉取失败：{exc}"
            task.updated_at = time.time()


# -------------------- 2. 批量提取 / 下载转文字 / AI 总结保存任务 --------------------


@dataclass
class BatchJob:
    job_id: str
    up_info: dict[str, Any]
    save_dir: str
    mode: str  # subtitle_first_fallback | subtitle_only | transcribe_all
    skip_existing: bool = True
    do_summarize: bool = False
    template_id: str = "detailed"
    custom_prompt: str = ""
    save_srt: bool = False
    include_transcript: bool = True
    items: list[dict[str, Any]] = field(default_factory=list)

    status: str = "running"  # running / done / cancelled / error
    message: str = "正在准备批量任务..."
    current_index: int = -1
    current_bvid: str = ""
    current_title: str = ""
    current_stage: str = ""
    current_progress: float = 0.0
    current_message: str = ""
    index_path: str = ""
    warning: str = ""
    is_login: bool | None = None
    error: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def stats(self) -> dict[str, int]:
        total = len(self.items)
        done = sum(1 for i in self.items if i["status"] == "done")
        native_cnt = sum(1 for i in self.items if i["status"] == "done" and i.get("method") == "native")
        asr_cnt = sum(1 for i in self.items if i["status"] == "done" and i.get("method") == "asr")
        skip_exists = sum(1 for i in self.items if i["status"] == "skipped_exists")
        skip_no_sub = sum(1 for i in self.items if i["status"] == "skipped_no_sub")
        failed = sum(1 for i in self.items if i["status"] == "error")
        finished = done + skip_exists + skip_no_sub + failed
        return {
            "total": total,
            "finished": finished,
            "done": done,
            "native_count": native_cnt,
            "asr_count": asr_cnt,
            "skipped_exists": skip_exists,
            "skipped_no_sub": skip_no_sub,
            "failed": failed,
        }

    def to_dict(self) -> dict[str, Any]:
        st = self.stats()
        total = max(1, st["total"])
        item_frac = (self.current_progress / 100.0) if self.status == "running" and self.current_index >= 0 else 0.0
        overall = min(100.0, ((st["finished"] + item_frac) / total) * 100.0)
        if self.status == "done":
            overall = 100.0
        return {
            "job_id": self.job_id,
            "up_info": self.up_info,
            "save_dir": self.save_dir,
            "mode": self.mode,
            "status": self.status,
            "message": self.message,
            "overall_progress": round(overall, 1),
            "stats": st,
            "current": {
                "index": self.current_index,
                "bvid": self.current_bvid,
                "title": self.current_title,
                "stage": self.current_stage,
                "progress": round(self.current_progress, 1),
                "message": self.current_message,
            },
            "index_path": self.index_path,
            "warning": self.warning,
            "is_login": self.is_login,
            "error": self.error,
            "items": self.items,
        }


class BatchManager:
    """UP 主视频批量提取字幕 / 下载转文字 / AI 总结保存管理器。"""

    def __init__(self) -> None:
        self._jobs: dict[str, BatchJob] = {}
        self._lock = threading.Lock()

    def start_job(
        self,
        up_info: dict[str, Any],
        videos: list[dict[str, Any]],
        save_dir: str,
        mode: str = "subtitle_first_fallback",
        skip_existing: bool = True,
        do_summarize: bool = False,
        template_id: str = "detailed",
        custom_prompt: str = "",
        save_srt: bool = False,
        include_transcript: bool = True,
    ) -> BatchJob:
        self._prune()
        cfg = load_config()
        resolved_dir = (save_dir or "").strip()
        if not resolved_dir:
            uname = sanitize_filename(str(up_info.get("uname") or "UP主"), max_len=40)
            mid = up_info.get("mid") or ""
            folder_name = f"{uname}_{mid}" if mid else uname
            resolved_dir = str(Path(cfg["save_dir"]) / folder_name)

        Path(resolved_dir).mkdir(parents=True, exist_ok=True)

        valid_mode = mode if mode in ("subtitle_first_fallback", "subtitle_only", "transcribe_all") else "subtitle_first_fallback"

        items: list[dict[str, Any]] = []
        for v in videos:
            bvid = str(v.get("bvid") or "").strip()
            if not bvid:
                continue
            items.append(
                {
                    "bvid": bvid,
                    "title": str(v.get("title") or bvid),
                    "length": str(v.get("length") or ""),
                    "duration": int(v.get("duration") or 0),
                    "created": int(v.get("created") or 0),
                    "url": str(v.get("url") or f"https://www.bilibili.com/video/{bvid}"),
                    "status": "pending",
                    "method": "",
                    "source": "",
                    "message": "等待处理",
                    "saved_filename": "",
                    "saved_path": "",
                }
            )

        job_id = uuid.uuid4().hex[:12]
        job = BatchJob(
            job_id=job_id,
            up_info=up_info or {},
            save_dir=str(Path(resolved_dir).expanduser().resolve()),
            mode=valid_mode,
            skip_existing=bool(skip_existing),
            do_summarize=bool(do_summarize),
            template_id=template_id or "detailed",
            custom_prompt=custom_prompt or "",
            save_srt=bool(save_srt),
            include_transcript=bool(include_transcript),
            items=items,
        )
        with self._lock:
            self._jobs[job_id] = job

        threading.Thread(target=self._run_job, args=(job,), daemon=True).start()
        return job

    def get_job(self, job_id: str) -> BatchJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def cancel_job(self, job_id: str) -> bool:
        job = self.get_job(job_id)
        if not job:
            return False
        job.cancel_event.set()
        if job.status == "running":
            job.message = "正在停止批量任务..."
            job.updated_at = time.time()
        return True

    def _prune(self) -> None:
        now = time.time()
        with self._lock:
            expired = [k for k, v in self._jobs.items() if v.status != "running" and now - v.updated_at > 7200]
            for k in expired:
                del self._jobs[k]

    def _run_job(self, job: BatchJob) -> None:
        try:
            cfg = load_config()
            cookie_str = cfg.get("bilibili_cookie", "")
            bili = BilibiliClient(cookie_str=cookie_str)
            if job.mode in ("subtitle_first_fallback", "subtitle_only"):
                try:
                    login_state = bili.check_login_status()
                    job.is_login = bool(login_state.get("is_login"))
                except Exception:
                    job.is_login = bool(bili.cookies.get("SESSDATA"))
                if not job.is_login:
                    job.warning = (
                        "当前未登录 B 站（或 Cookie 已失效），B 站接口不会返回 AI 字幕，"
                        "请在右上角「设置 → B站登录」扫码登录后重新运行。"
                    )
            existing_bvids = find_existing_bvids(job.save_dir) if job.skip_existing else set()

            total = len(job.items)
            for idx, item in enumerate(job.items):
                if job.cancel_event.is_set():
                    break

                bvid = item["bvid"]
                job.current_index = idx
                job.current_bvid = bvid
                job.current_title = item["title"]
                job.current_progress = 0.0
                job.message = f"正在处理 ({idx + 1}/{total})：{item['title']}"
                job.updated_at = time.time()

                # 断点跳过已保存的视频
                if job.skip_existing and bvid in existing_bvids:
                    item["status"] = "skipped_exists"
                    item["message"] = "目录中已存在，已跳过"
                    # 查找已有文件名便于汇总表链接
                    matched = list(Path(job.save_dir).glob(f"*{bvid}*.md"))
                    if matched:
                        item["saved_filename"] = matched[0].name
                        item["saved_path"] = str(matched[0])
                    job.updated_at = time.time()
                    continue

                try:
                    self._process_single_item(job, item, bili, cfg, cookie_str)
                except TranscribeCancelled:
                    item["status"] = "cancelled"
                    item["message"] = "任务已取消"
                    break
                except Exception as exc:
                    item["status"] = "error"
                    item["message"] = f"失败：{exc}"

                # 每完成 1 条就更新索引，防止中途停止丢进度
                try:
                    idx_path = write_batch_index(job.save_dir, job.up_info, job.items)
                    job.index_path = str(idx_path)
                except Exception:
                    pass

                job.updated_at = time.time()
                # 温和节流，降低 B 站风控概率
                if idx + 1 < total and not job.cancel_event.is_set():
                    time.sleep(0.8)

            # 最终写入汇总索引
            try:
                idx_path = write_batch_index(job.save_dir, job.up_info, job.items)
                job.index_path = str(idx_path)
            except Exception:
                pass

            st = job.stats()
            if job.cancel_event.is_set():
                job.status = "cancelled"
                job.message = (
                    f"已手动停止：成功 {st['done']}，跳过 {st['skipped_exists'] + st['skipped_no_sub']}，失败 {st['failed']}。"
                )
            else:
                job.status = "done"
                job.current_progress = 100.0
                job.message = (
                    f"批量处理完成！成功 {st['done']}（原生字幕 {st['native_count']} / 转文字 {st['asr_count']}），"
                    f"已存在跳过 {st['skipped_exists']}，无字幕跳过 {st['skipped_no_sub']}，失败 {st['failed']}。"
                )
            job.updated_at = time.time()
        except Exception as exc:
            job.status = "error"
            job.error = str(exc)
            job.message = f"批量任务异常终止：{exc}"
            job.updated_at = time.time()

    def _process_single_item(
        self,
        job: BatchJob,
        item: dict[str, Any],
        bili: BilibiliClient,
        cfg: dict[str, Any],
        cookie_str: str,
    ) -> None:
        bvid = item["bvid"]
        video_dict: dict[str, Any] | None = None
        segments: list[dict[str, Any]] = []
        source = ""
        method = ""

        # 第一步：当模式允许时，优先提取原生字幕
        if job.mode in ("subtitle_first_fallback", "subtitle_only"):
            item["status"] = "running"
            item["message"] = "正在提取 B 站原生字幕..."
            job.current_stage = "提取字幕"
            job.current_progress = 15.0
            job.current_message = "正在请求 B 站原生 CC/AI 字幕..."
            job.updated_at = time.time()

            res = bili.fetch_subtitles(bvid, skip_login_check=True)
            video_dict = res["video"]
            if res.get("has_subtitles") and res.get("segments"):
                segments = res["segments"]
                source = res.get("source") or "B站原生字幕"
                method = "native"
                job.current_progress = 70.0 if job.do_summarize else 90.0
            else:
                if res.get("need_login_hint") and not job.warning:
                    job.is_login = res.get("is_login")
                    job.warning = (
                        "检测到 B 站登录态失效或未登录，部分/全部 AI 字幕无法读取，"
                        "请在右上角「设置 → B站登录」扫码登录后重试。"
                    )
                if job.mode == "subtitle_only":
                    item["status"] = "skipped_no_sub"
                    if res.get("need_login_hint"):
                        item["message"] = "未登录B站或登录态失效，无法读取AI字幕"
                    else:
                        item["message"] = "无原生字幕，已跳过"
                    job.current_progress = 100.0
                    return

        # 第二步：无原生字幕且允许兜底，或模式为 transcribe_all -> 下载音频并转文字
        if not segments:
            item["status"] = "running"
            item["message"] = "正在下载音频并转文字..."
            job.current_stage = "下载转文字"
            job.current_progress = 5.0
            job.current_message = "正在解析视频音频流..."
            job.updated_at = time.time()

            v_obj = bili.get_video_info(bvid)
            video_dict = v_obj.to_dict()
            work_dir = TEMP_DIR / f"batch_{job.job_id}_{bvid}"
            try:
                def on_dl(pct: float, msg: str) -> None:
                    job.current_stage = "下载音频"
                    job.current_progress = pct * (0.75 if job.do_summarize else 0.95)
                    job.current_message = msg
                    item["message"] = msg
                    job.updated_at = time.time()

                audio_path = download_bilibili_audio(
                    bili_client=bili,
                    video=v_obj,
                    work_dir=work_dir,
                    cookie_str=cookie_str,
                    on_progress=on_dl,
                    cancel_event=job.cancel_event,
                )

                def on_asr(_st: str, pct: float, msg: str) -> None:
                    job.current_stage = "语音转文字"
                    job.current_progress = pct * (0.75 if job.do_summarize else 0.95)
                    job.current_message = msg
                    item["message"] = msg
                    job.updated_at = time.time()

                asr_mode = (cfg.get("asr_mode") or "local").lower()
                if asr_mode == "cloud":
                    segments, source = transcribe_with_cloud_asr(
                        audio_path=audio_path,
                        cfg=cfg,
                        on_progress=on_asr,
                        cancel_event=job.cancel_event,
                    )
                else:
                    segments, source = transcribe_with_faster_whisper(
                        audio_path=audio_path,
                        cfg=cfg,
                        total_duration=float(v_obj.duration),
                        on_progress=on_asr,
                        cancel_event=job.cancel_event,
                    )
                method = "asr"
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)

        if job.cancel_event.is_set():
            raise TranscribeCancelled("任务已取消")

        # 补充发布时间戳（若 fetch_subtitles / view 已带 pubdate 则保留，否则用列表中的 created）
        if video_dict is None:
            video_dict = {
                "bvid": bvid,
                "title": item["title"],
                "owner_name": job.up_info.get("uname") or "",
                "duration": item.get("duration") or 0,
                "pubdate": item.get("created") or 0,
                "url": item["url"],
            }
        elif not video_dict.get("pubdate") and item.get("created"):
            video_dict["pubdate"] = item["created"]

        # 第三步：可选 AI 总结
        summary_text = ""
        used_model = ""
        if job.do_summarize and segments:
            job.current_stage = "AI 总结"
            job.current_progress = 82.0
            job.current_message = "正在调用 AI 生成总结..."
            item["message"] = "正在生成 AI 总结..."
            job.updated_at = time.time()
            summary_text, used_model = generate_summary(
                video=video_dict,
                segments=segments,
                template_id=job.template_id,
                custom_prompt=job.custom_prompt,
                cfg=cfg,
            )

        # 第四步：保存到指定目录
        job.current_stage = "保存文件"
        job.current_progress = 96.0
        job.current_message = "正在写入 Markdown 文件..."
        job.updated_at = time.time()

        saved = save_note(
            video=video_dict,
            segments=segments,
            summary=summary_text,
            source=source,
            model=used_model,
            include_transcript=job.include_transcript,
            save_srt=job.save_srt,
            cfg=cfg,
            custom_save_dir=job.save_dir,
        )

        item["status"] = "done"
        item["method"] = method
        item["source"] = source
        item["saved_filename"] = saved["filename"]
        item["saved_path"] = saved["path"]
        item["message"] = f"已保存（{len(segments)} 条字幕{' + AI总结' if summary_text else ''}）"
        job.current_progress = 100.0


up_fetch_manager = UpFetchManager()
batch_manager = BatchManager()
