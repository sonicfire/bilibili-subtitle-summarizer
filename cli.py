"""命令行版本（CLI）：支持单视频提取/转写/总结，以及 UP 主全量视频批量提取保存。

示例：
    # 单视频
    python cli.py BV1xx411c7mD
    python cli.py BV1xx411c7mD --transcribe --summarize --srt

    # UP 主批量（按昵称、UID 或空间链接）
    python cli.py --up "影视飓风" --out "D:\\B站笔记\\影视飓风" --mode auto --limit 20
    python cli.py --up 946974 --mode subtitle-only --out "D:\\B站笔记\\影视飓风" --srt
    python cli.py --up https://space.bilibili.com/946974 --mode transcribe-all --summarize
"""

from __future__ import annotations

import argparse
import shutil
import sys
import time
import uuid
from pathlib import Path

from batch_manager import batch_manager
from bilibili_client import BilibiliClient
from config import TEMP_DIR, load_config
from summarizer import (
    format_duration_cn,
    generate_summary,
    sanitize_filename,
    save_note,
    segments_to_timestamped_text,
)
from transcriber import (
    download_bilibili_audio,
    transcribe_with_cloud_asr,
    transcribe_with_faster_whisper,
)


def _run_up_batch(args: argparse.Namespace) -> int:
    cfg = load_config()
    bili = BilibiliClient(cookie_str=cfg.get("bilibili_cookie", ""))

    mid, keyword = bili.parse_up_input(args.up)
    if mid is None:
        print(f"[1/3] 正在搜索 UP 主：{keyword}")
        users = bili.search_up_users(keyword, page=1, page_size=5)
        if not users:
            print("未找到匹配的 UP 主。")
            return 1
        chosen = users[0]
        mid = chosen["mid"]
        print(f"  匹配到 UP 主：{chosen['uname']}（UID: {mid}，粉丝: {chosen['fans']}，投稿: {chosen['videos']}）")
        if len(users) > 1:
            others = ", ".join(f"{u['uname']}({u['mid']})" for u in users[1:4])
            print(f"  （其他候选：{others}，如需指定请直接传入 UID）")
    up_info = bili.get_up_info(mid)

    print(f"[2/3] 正在拉取 UP 主「{up_info['uname']}」的视频列表...")
    videos, total = bili.fetch_all_up_videos(
        mid=mid,
        order=args.order,
        keyword=args.keyword or "",
        max_count=args.limit,
        on_progress=lambda fetched, tot: print(f"  已拉取 {fetched} / {tot} 个视频...", end="\r", flush=True),
    )
    print(f"\n  共获取 {len(videos)} 个视频（UP 主总投稿 {total}）。")
    if not videos:
        print("没有符合条件的视频。")
        return 0

    save_dir = args.out
    if not save_dir:
        folder = f"{sanitize_filename(up_info['uname'], 40)}_{up_info['mid']}"
        save_dir = str(Path(cfg["save_dir"]) / folder)

    mode_map = {
        "auto": "subtitle_first_fallback",
        "subtitle-only": "subtitle_only",
        "transcribe-all": "transcribe_all",
    }
    mode = mode_map[args.mode]

    print(f"[3/3] 开始批量处理（模式：{args.mode}，保存目录：{save_dir}）")
    job = batch_manager.start_job(
        up_info=up_info,
        videos=videos,
        save_dir=save_dir,
        mode=mode,
        skip_existing=not args.no_skip_existing,
        do_summarize=args.summarize,
        template_id=args.template or "detailed",
        save_srt=args.srt,
    )

    last_msg = ""
    try:
        while job.status == "running":
            snap = job.to_dict()
            cur = snap["current"]
            line = f"[{snap['overall_progress']:5.1f}%] ({snap['stats']['finished']}/{snap['stats']['total']}) {cur['bvid']} {cur['stage']}: {cur['message']}"
            if line != last_msg:
                print(" ", line)
                last_msg = line
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\n收到中断信号，正在停止批量任务...")
        batch_manager.cancel_job(job.job_id)
        while job.status == "running":
            time.sleep(0.3)

    snap = job.to_dict()
    print("\n" + "=" * 60)
    print(snap["message"])
    print(f"保存目录：{snap['save_dir']}")
    if snap.get("index_path"):
        print(f"索引文件：{snap['index_path']}")
    print("=" * 60)
    return 0 if snap["status"] in ("done", "cancelled") else 1


def _run_single(args: argparse.Namespace) -> int:
    cfg = load_config()
    bili = BilibiliClient(cookie_str=cfg.get("bilibili_cookie", ""))

    print(f"[1/3] 正在获取视频信息与原生字幕：{args.video}")
    res = bili.fetch_subtitles(args.video, page=args.page, preferred_lan=args.lan)
    video = res["video"]
    segments = res["segments"]
    source = res.get("source") or ""

    print(f"  标题：{video['title']}")
    print(f"  UP主：{video['owner_name']} | 时长：{format_duration_cn(video['duration'])} | BV：{video['bvid']}")

    if segments and not args.transcribe:
        print(f"  已提取原生字幕：{source}（共 {len(segments)} 条）")
    else:
        if not segments and not args.transcribe:
            if res.get("need_login_hint"):
                print("  [提示] 当前未登录 B 站，无法读取 AI/CC 字幕。请先运行 Web 端扫码登录，或加 --transcribe 下载音频转文字。")
            else:
                print("  [提示] 该视频无原生字幕。如需下载音频并转文字，请加上 --transcribe 参数。")
            return 1

        print("[2/3] 正在下载音频并转文字...")
        work_dir = TEMP_DIR / f"cli_{uuid.uuid4().hex[:8]}"
        try:
            video_obj = bili.get_video_info(video["bvid"], page=video["page"])
            audio_path = download_bilibili_audio(
                bili_client=bili,
                video=video_obj,
                work_dir=work_dir,
                cookie_str=cfg.get("bilibili_cookie", ""),
                on_progress=lambda pct, msg: print(f"  [{pct:5.1f}%] {msg}"),
            )
            if (cfg.get("asr_mode") or "local").lower() == "cloud":
                segments, source = transcribe_with_cloud_asr(
                    audio_path=audio_path,
                    cfg=cfg,
                    on_progress=lambda _st, pct, msg: print(f"  [{pct:5.1f}%] {msg}"),
                )
            else:
                segments, source = transcribe_with_faster_whisper(
                    audio_path=audio_path,
                    cfg=cfg,
                    total_duration=float(video["duration"]),
                    on_progress=lambda _st, pct, msg: print(f"  [{pct:5.1f}%] {msg}"),
                )
            print(f"  转写完成：{source}（共 {len(segments)} 条）")
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    summary = ""
    used_model = ""
    if args.summarize:
        print("[3/3] 正在生成 AI 总结...")
        summary, used_model = generate_summary(
            video=video,
            segments=segments,
            template_id=args.template,
            cfg=cfg,
        )
        print("\n" + "=" * 56)
        print(summary)
        print("=" * 56 + "\n")
    else:
        preview = segments_to_timestamped_text(segments[:10])
        print("\n--- 字幕预览（前 10 条）---\n" + preview + "\n")

    if not args.no_save:
        saved = save_note(
            video=video,
            segments=segments,
            summary=summary,
            source=source,
            model=used_model,
            save_srt=args.srt,
            cfg=cfg,
            custom_save_dir=args.out,
        )
        print(f"已保存 Markdown：{saved['path']}")
        if saved.get("srt_path"):
            print(f"已保存 SRT 字幕：{saved['srt_path']}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="B 站字幕提取与总结保存 CLI（支持单视频与 UP 主全量批量）")
    parser.add_argument("video", nargs="?", help="单视频模式：B 站视频 BV 号、AV 号或链接")
    parser.add_argument("--up", help="UP 主批量模式：输入 UP 主昵称、UID 或空间链接")
    parser.add_argument("--out", default=None, help="指定保存目录路径")
    parser.add_argument(
        "--mode",
        default="auto",
        choices=["auto", "subtitle-only", "transcribe-all"],
        help="UP 主批量模式处理策略：auto(字幕优先,无字幕自动转文字) / subtitle-only / transcribe-all",
    )
    parser.add_argument("--limit", type=int, default=0, help="UP 主批量模式最大拉取视频数（0 表示全部）")
    parser.add_argument("--order", default="pubdate", choices=["pubdate", "click", "stow"], help="UP 主视频排序")
    parser.add_argument("--keyword", default="", help="按视频标题关键词过滤 UP 主投稿")
    parser.add_argument("--no-skip-existing", action="store_true", help="批量模式不跳过目录中已存在的 BV 号文件")

    parser.add_argument("-p", "--page", type=int, default=None, help="单视频模式：指定分 P")
    parser.add_argument("--lan", default=None, help="单视频模式：指定字幕语言代码，例如 zh-CN / ai-zh")
    parser.add_argument("--transcribe", action="store_true", help="单视频模式：下载音频并转文字")
    parser.add_argument("--summarize", action="store_true", help="调用配置的 AI 模型生成总结")
    parser.add_argument(
        "--template",
        default=None,
        choices=["detailed", "concise", "study", "custom"],
        help="AI 总结模板",
    )
    parser.add_argument("--srt", action="store_true", help="保存 Markdown 时同时导出 .srt 字幕")
    parser.add_argument("--no-save", action="store_true", help="单视频模式：仅打印结果，不写入本地文件")
    args = parser.parse_args()

    if args.up:
        return _run_up_batch(args)
    if args.video:
        return _run_single(args)

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
