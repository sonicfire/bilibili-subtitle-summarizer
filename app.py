"""B 站字幕提取与 AI 总结保存助手 — Flask Web 服务入口。"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any

from flask import Flask, Response, jsonify, render_template, request, stream_with_context

from batch_manager import batch_manager, up_fetch_manager
from bilibili_client import BilibiliClient, BilibiliError
from config import PROJECT_DIR, get_public_config, load_config, save_config
from summarizer import (
    SummaryError,
    delete_saved_note,
    list_saved_notes,
    read_saved_note,
    save_note,
    segments_to_plain_text,
    segments_to_srt,
    segments_to_timestamped_text,
    stream_summary_events,
    test_llm_connection,
)
from transcriber import check_runtime_capabilities, transcribe_manager

app = Flask(
    __name__,
    template_folder=str(PROJECT_DIR / "templates"),
    static_folder=str(PROJECT_DIR / "static"),
)
app.config["JSON_AS_ASCII"] = False


def _json_error(message: str, status: int = 400) -> tuple[Response, int]:
    return jsonify({"ok": False, "error": message}), status


@app.route("/")
def index() -> str:
    return render_template("index.html")


@app.route("/api/health", methods=["GET"])
def api_health() -> Response:
    return jsonify({"ok": True, "capabilities": check_runtime_capabilities()})


@app.route("/api/config", methods=["GET"])
def api_get_config() -> Response:
    cfg = load_config()
    pub = get_public_config(cfg)
    pub["capabilities"] = check_runtime_capabilities()
    return jsonify({"ok": True, "config": pub})


@app.route("/api/config", methods=["POST"])
def api_save_config() -> Response | tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    try:
        cfg = save_config(payload)
        pub = get_public_config(cfg)
        pub["capabilities"] = check_runtime_capabilities()
        return jsonify({"ok": True, "config": pub})
    except Exception as exc:
        return _json_error(f"保存配置失败：{exc}", 500)


# -------------------- B 站登录与字幕提取 --------------------


@app.route("/api/bili/status", methods=["GET"])
def api_bili_status() -> Response:
    cfg = load_config()
    try:
        client = BilibiliClient(cookie_str=cfg.get("bilibili_cookie", ""))
        status = client.check_login_status()
        return jsonify({"ok": True, **status})
    except Exception as exc:
        return jsonify({"ok": True, "is_login": False, "uname": "", "error": str(exc)})


@app.route("/api/bili/qr/generate", methods=["POST"])
def api_bili_qr_generate() -> Response | tuple[Response, int]:
    try:
        client = BilibiliClient()
        data = client.generate_qr_login()
        return jsonify({"ok": True, **data})
    except Exception as exc:
        return _json_error(f"生成 B 站二维码失败：{exc}", 500)


@app.route("/api/bili/qr/poll", methods=["GET"])
def api_bili_qr_poll() -> Response | tuple[Response, int]:
    qrcode_key = (request.args.get("qrcode_key") or "").strip()
    if not qrcode_key:
        return _json_error("缺少 qrcode_key 参数。")
    try:
        client = BilibiliClient()
        res = client.poll_qr_login(qrcode_key)
        if res.get("status") == "success" and res.get("cookie"):
            save_config({"bilibili_cookie": res["cookie"]})
            authed = BilibiliClient(cookie_str=res["cookie"]).check_login_status()
            res["login"] = authed
            res.pop("cookie", None)
        return jsonify({"ok": True, **res})
    except Exception as exc:
        return _json_error(f"查询扫码状态失败：{exc}", 500)


@app.route("/api/extract", methods=["POST"])
def api_extract() -> Response | tuple[Response, int]:
    """优先提取 B 站原生 CC / AI 字幕。"""
    payload = request.get_json(silent=True) or {}
    raw_input = str(payload.get("input") or "").strip()
    page_val = payload.get("page")
    page = int(page_val) if page_val not in (None, "") else None
    preferred_lan = str(payload.get("lan") or "").strip() or None

    if not raw_input:
        return _json_error("请输入 B 站视频 BV 号、AV 号或链接。")

    cfg = load_config()
    try:
        client = BilibiliClient(cookie_str=cfg.get("bilibili_cookie", ""))
        result = client.fetch_subtitles(raw_input, page=page, preferred_lan=preferred_lan)
        return jsonify({"ok": True, **result})
    except BilibiliError as exc:
        return _json_error(str(exc), 400)
    except Exception as exc:
        return _json_error(f"提取字幕时发生错误：{exc}", 500)


# -------------------- 下载音频并转文字（按需按钮） --------------------


@app.route("/api/transcribe/start", methods=["POST"])
def api_transcribe_start() -> Response | tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    raw_input = str(payload.get("input") or "").strip()
    page_val = payload.get("page")
    page = int(page_val) if page_val not in (None, "") else None

    if not raw_input:
        return _json_error("请先输入 B 站视频 BV 号、AV 号或链接。")

    task = transcribe_manager.start_task(raw_input=raw_input, page=page)
    return jsonify({"ok": True, "task": task.to_dict()})


@app.route("/api/transcribe/status/<task_id>", methods=["GET"])
def api_transcribe_status(task_id: str) -> Response | tuple[Response, int]:
    task = transcribe_manager.get_task(task_id)
    if not task:
        return _json_error("未找到对应的转写任务。", 404)
    return jsonify({"ok": True, "task": task.to_dict()})


@app.route("/api/transcribe/cancel/<task_id>", methods=["POST"])
def api_transcribe_cancel(task_id: str) -> Response | tuple[Response, int]:
    ok = transcribe_manager.cancel_task(task_id)
    if not ok:
        return _json_error("未找到对应的转写任务。", 404)
    return jsonify({"ok": True})


# -------------------- AI 总结（SSE 流式）与测试 --------------------


@app.route("/api/llm/test", methods=["POST"])
def api_llm_test() -> Response | tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    cfg = load_config()
    # 允许用户测试表单中尚未保存的新参数
    for field in ("llm_provider", "llm_base_url", "llm_model", "llm_temperature"):
        if field in payload and payload[field] not in (None, ""):
            cfg[field] = payload[field]
    if payload.get("llm_api_key"):
        cfg["llm_api_key"] = str(payload["llm_api_key"]).strip()

    try:
        res = test_llm_connection(cfg)
        return jsonify(res)
    except Exception as exc:
        return _json_error(f"连接测试失败：{exc}", 400)


@app.route("/api/summarize", methods=["POST"])
def api_summarize() -> Response | tuple[Response, int]:
    """流式生成 AI 总结（SSE）。"""
    payload = request.get_json(silent=True) or {}
    video = payload.get("video") or {}
    segments = payload.get("segments") or []
    template_id = payload.get("template_id")
    custom_prompt = payload.get("custom_prompt")

    if not segments:
        return _json_error("当前没有字幕内容可供总结。")

    cfg = load_config()

    def generate():
        try:
            for event in stream_summary_events(
                video=video,
                segments=segments,
                template_id=template_id,
                custom_prompt=custom_prompt,
                cfg=cfg,
            ):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        except Exception as exc:
            err_evt = {"type": "error", "error": str(exc)}
            yield f"data: {json.dumps(err_evt, ensure_ascii=False)}\n\n"

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# -------------------- 保存、导出与历史记录 --------------------


@app.route("/api/save", methods=["POST"])
def api_save() -> Response | tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    video = payload.get("video") or {}
    segments = payload.get("segments") or []
    summary = str(payload.get("summary") or "")
    source = str(payload.get("source") or "")
    model = str(payload.get("model") or "")
    include_transcript = payload.get("include_transcript")
    save_srt = bool(payload.get("save_srt", False))

    if not segments and not summary.strip():
        return _json_error("没有可保存的字幕或总结内容。")

    try:
        saved = save_note(
            video=video,
            segments=segments,
            summary=summary,
            source=source,
            model=model,
            include_transcript=include_transcript,
            save_srt=save_srt,
        )
        return jsonify({"ok": True, "saved": saved})
    except Exception as exc:
        return _json_error(f"保存失败：{exc}", 500)


@app.route("/api/export", methods=["POST"])
def api_export() -> Response | tuple[Response, int]:
    """实时导出 SRT / TXT 文本内容。"""
    payload = request.get_json(silent=True) or {}
    fmt = str(payload.get("format") or "txt").lower()
    segments = payload.get("segments") or []
    if not segments:
        return _json_error("当前没有字幕内容可导出。")

    if fmt == "srt":
        content = segments_to_srt(segments)
        ext = "srt"
    elif fmt == "timestamped":
        content = segments_to_timestamped_text(segments)
        ext = "txt"
    else:
        content = segments_to_plain_text(segments)
        ext = "txt"

    return jsonify({"ok": True, "ext": ext, "content": content})


@app.route("/api/saved", methods=["GET"])
def api_list_saved() -> Response:
    notes = list_saved_notes()
    cfg = load_config()
    return jsonify({"ok": True, "save_dir": cfg["save_dir"], "notes": notes})


@app.route("/api/saved/<path:filename>", methods=["GET"])
def api_read_saved(filename: str) -> Response | tuple[Response, int]:
    try:
        note = read_saved_note(filename)
        return jsonify({"ok": True, "note": note})
    except SummaryError as exc:
        return _json_error(str(exc), 404)
    except Exception as exc:
        return _json_error(f"读取失败：{exc}", 500)


@app.route("/api/saved/<path:filename>", methods=["DELETE"])
def api_delete_saved(filename: str) -> Response | tuple[Response, int]:
    try:
        delete_saved_note(filename)
        return jsonify({"ok": True})
    except SummaryError as exc:
        return _json_error(str(exc), 404)
    except Exception as exc:
        return _json_error(f"删除失败：{exc}", 500)


@app.route("/api/open-folder", methods=["POST"])
def api_open_folder() -> Response | tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    custom_path = str(payload.get("path") or "").strip()
    cfg = load_config()
    save_dir = Path(custom_path or cfg["save_dir"]).expanduser().resolve()
    save_dir.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == "win32":
            os.startfile(str(save_dir))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(save_dir)])
        else:
            subprocess.Popen(["xdg-open", str(save_dir)])
        return jsonify({"ok": True, "path": str(save_dir)})
    except Exception as exc:
        return _json_error(f"打开目录失败：{exc}", 500)


@app.route("/api/pick-folder", methods=["POST"])
def api_pick_folder() -> Response | tuple[Response, int]:
    """通过独立子进程弹出系统文件夹选择框（避免 Tk 线程冲突）。"""
    payload = request.get_json(silent=True) or {}
    cfg = load_config()
    initial = str(payload.get("initial_dir") or cfg["save_dir"] or "").strip()
    initial_path = Path(initial).expanduser()
    if not initial_path.exists():
        initial_path = Path(cfg["save_dir"]).expanduser()
        initial_path.mkdir(parents=True, exist_ok=True)

    script = (
        "import sys, tkinter as tk\n"
        "from tkinter import filedialog\n"
        "root = tk.Tk()\n"
        "root.withdraw()\n"
        "root.attributes('-topmost', True)\n"
        "path = filedialog.askdirectory(title='选择批量保存目录', initialdir=sys.argv[1])\n"
        "root.destroy()\n"
        "print(path or '')\n"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script, str(initial_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        chosen = (proc.stdout or "").strip()
        return jsonify({"ok": True, "path": chosen, "cancelled": not bool(chosen)})
    except Exception as exc:
        return _json_error(f"无法打开系统目录选择框：{exc}", 500)


# -------------------- UP 主搜索、全量视频拉取与批量处理 --------------------


@app.route("/api/up/search", methods=["POST"])
def api_up_search() -> Response | tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    raw_input = str(payload.get("input") or "").strip()
    if not raw_input:
        return _json_error("请输入 UP 主昵称、UID 或空间链接。")

    cfg = load_config()
    try:
        client = BilibiliClient(cookie_str=cfg.get("bilibili_cookie", ""))
        mid, keyword = client.parse_up_input(raw_input)
        if mid is not None:
            info = client.get_up_info(mid)
            return jsonify({"ok": True, "direct": True, "users": [info]})
        users = client.search_up_users(keyword, page=1, page_size=12)
        return jsonify({"ok": True, "direct": False, "users": users})
    except BilibiliError as exc:
        return _json_error(str(exc), 400)
    except Exception as exc:
        return _json_error(f"搜索 UP 主失败：{exc}", 500)


@app.route("/api/up/videos/start", methods=["POST"])
def api_up_videos_start() -> Response | tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    mid = payload.get("mid")
    if not mid:
        return _json_error("缺少 UP 主 mid 参数。")
    order = str(payload.get("order") or "pubdate").strip()
    keyword = str(payload.get("keyword") or "").strip()
    try:
        max_count = max(0, int(payload.get("max_count") or 0))
    except (TypeError, ValueError):
        max_count = 0

    task = up_fetch_manager.start(mid=int(mid), order=order, keyword=keyword, max_count=max_count)
    return jsonify({"ok": True, "task": task.to_dict(include_videos=False)})


@app.route("/api/up/videos/status/<task_id>", methods=["GET"])
def api_up_videos_status(task_id: str) -> Response | tuple[Response, int]:
    task = up_fetch_manager.get(task_id)
    if not task:
        return _json_error("未找到对应的拉取任务。", 404)
    return jsonify({"ok": True, "task": task.to_dict(include_videos=True)})


@app.route("/api/up/videos/cancel/<task_id>", methods=["POST"])
def api_up_videos_cancel(task_id: str) -> Response | tuple[Response, int]:
    ok = up_fetch_manager.cancel(task_id)
    if not ok:
        return _json_error("未找到对应的拉取任务。", 404)
    return jsonify({"ok": True})


@app.route("/api/batch/start", methods=["POST"])
def api_batch_start() -> Response | tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    up_info = payload.get("up_info") or {}
    videos = payload.get("videos") or []
    if not videos:
        return _json_error("请先勾选至少一个要处理的视频。")

    save_dir = str(payload.get("save_dir") or "").strip()
    mode = str(payload.get("mode") or "subtitle_first_fallback").strip()
    skip_existing = bool(payload.get("skip_existing", True))
    do_summarize = bool(payload.get("do_summarize", False))
    template_id = str(payload.get("template_id") or "detailed").strip()
    custom_prompt = str(payload.get("custom_prompt") or "")
    save_srt = bool(payload.get("save_srt", False))
    include_transcript = bool(payload.get("include_transcript", True))

    try:
        job = batch_manager.start_job(
            up_info=up_info,
            videos=videos,
            save_dir=save_dir,
            mode=mode,
            skip_existing=skip_existing,
            do_summarize=do_summarize,
            template_id=template_id,
            custom_prompt=custom_prompt,
            save_srt=save_srt,
            include_transcript=include_transcript,
        )
        return jsonify({"ok": True, "job": job.to_dict()})
    except Exception as exc:
        return _json_error(f"启动批量任务失败：{exc}", 500)


@app.route("/api/batch/status/<job_id>", methods=["GET"])
def api_batch_status(job_id: str) -> Response | tuple[Response, int]:
    job = batch_manager.get_job(job_id)
    if not job:
        return _json_error("未找到对应的批量任务。", 404)
    return jsonify({"ok": True, "job": job.to_dict()})


@app.route("/api/batch/cancel/<job_id>", methods=["POST"])
def api_batch_cancel(job_id: str) -> Response | tuple[Response, int]:
    ok = batch_manager.cancel_job(job_id)
    if not ok:
        return _json_error("未找到对应的批量任务。", 404)
    return jsonify({"ok": True})


def _find_available_port(host: str, preferred_port: int) -> int:
    for port in range(preferred_port, preferred_port + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    return preferred_port


def main() -> None:
    parser = argparse.ArgumentParser(description="B 站字幕提取与 AI 总结保存助手")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=5179, help="监听端口（默认 5179）")
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    args = parser.parse_args()

    load_config()
    port = _find_available_port(args.host, args.port)
    url = f"http://{args.host}:{port}"

    print("=" * 56)
    print("  B 站字幕提取与 AI 总结保存助手 已启动")
    print(f"  访问地址：{url}")
    print("  按 Ctrl+C 停止服务")
    print("=" * 56)

    if not args.no_browser:
        threading.Timer(0.9, lambda: webbrowser.open(url)).start()

    app.run(host=args.host, port=port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
