"""AI 总结、字幕格式化（SRT/TXT/时间戳）与本地 Markdown 保存/历史管理模块。"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import Any, Iterator

from openai import OpenAI

from config import DEFAULT_SAVE_DIR, SUMMARY_TEMPLATES, load_config

INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
MAX_SINGLE_PASS_CHARS = 26000
CHUNK_SIZE_CHARS = 18000


class SummaryError(Exception):
    """AI 总结或保存异常。"""


def format_timestamp(seconds: float) -> str:
    """将秒数格式化为 MM:SS 或 HH:MM:SS。"""
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_srt_time(seconds: float) -> str:
    """将秒数格式化为 SRT 标准时间 HH:MM:SS,mmm。"""
    ms_total = max(0, int(round(seconds * 1000)))
    h, rem = divmod(ms_total, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def format_duration_cn(seconds: int) -> str:
    total = max(0, int(seconds or 0))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}小时{m:02d}分{s:02d}秒"
    return f"{m}分{s:02d}秒"


def segments_to_timestamped_text(segments: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for seg in segments:
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        ts = format_timestamp(float(seg.get("start", 0.0)))
        lines.append(f"[{ts}] {text}")
    return "\n".join(lines)


def segments_to_plain_text(segments: list[dict[str, Any]]) -> str:
    """将字幕按停顿自然分段拼接为易读纯文本。"""
    paragraphs: list[str] = []
    buf: list[str] = []
    prev_end: float | None = None

    for seg in segments:
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        start = float(seg.get("start", 0.0))
        end = float(seg.get("end", start))

        if prev_end is not None and (start - prev_end > 2.8 or len("".join(buf)) > 260):
            paragraphs.append(" ".join(buf))
            buf = []
        buf.append(text)
        prev_end = end

    if buf:
        paragraphs.append(" ".join(buf))
    return "\n\n".join(paragraphs)


def segments_to_srt(segments: list[dict[str, Any]]) -> str:
    blocks: list[str] = []
    idx = 0
    for seg in segments:
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        idx += 1
        start = float(seg.get("start", 0.0))
        end = max(start + 0.2, float(seg.get("end", start + 2.0)))
        blocks.append(f"{idx}\n{format_srt_time(start)} --> {format_srt_time(end)}\n{text}")
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def sanitize_filename(name: str, max_len: int = 60) -> str:
    cleaned = INVALID_FILENAME_CHARS.sub("_", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned or "bilibili_video"


def _build_openai_client(cfg: dict[str, Any]) -> tuple[OpenAI, str, float]:
    base_url = (cfg.get("llm_base_url") or "").strip()
    api_key = (cfg.get("llm_api_key") or "").strip()
    model = (cfg.get("llm_model") or "").strip()
    temperature = float(cfg.get("llm_temperature", 0.3))
    provider = (cfg.get("llm_provider") or "").lower()

    if not base_url:
        raise SummaryError("未配置大模型 Base URL，请在右上角「设置」中配置。")
    if not model:
        raise SummaryError("未配置大模型名称（Model），请在右上角「设置」中配置。")
    if not api_key:
        if provider == "ollama" or "localhost" in base_url or "127.0.0.1" in base_url:
            api_key = "ollama"
        else:
            raise SummaryError("未配置大模型 API Key，请在右上角「设置」中填写后重试。")

    client = OpenAI(api_key=api_key, base_url=base_url, timeout=120.0)
    return client, model, temperature


def test_llm_connection(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """测试大模型 API 连通性。"""
    cfg = cfg or load_config()
    client, model, _ = _build_openai_client(cfg)
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": "请回复“连接正常”四个字。"}],
        max_tokens=20,
        temperature=0,
    )
    reply = (resp.choices[0].message.content or "").strip() if resp.choices else ""
    return {"ok": True, "model": model, "reply": reply}


def _resolve_system_prompt(template_id: str, custom_prompt: str = "") -> str:
    if template_id == "custom" and custom_prompt.strip():
        return custom_prompt.strip()
    tpl = SUMMARY_TEMPLATES.get(template_id) or SUMMARY_TEMPLATES["detailed"]
    return tpl["prompt"] or SUMMARY_TEMPLATES["detailed"]["prompt"]


def _split_lines_into_chunks(text: str, max_chars: int = CHUNK_SIZE_CHARS) -> list[str]:
    lines = text.splitlines()
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for line in lines:
        if cur and cur_len + len(line) + 1 > max_chars:
            chunks.append("\n".join(cur))
            cur = []
            cur_len = 0
        cur.append(line)
        cur_len += len(line) + 1
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def stream_summary_events(
    video: dict[str, Any],
    segments: list[dict[str, Any]],
    template_id: str | None = None,
    custom_prompt: str | None = None,
    cfg: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    """流式生成 AI 总结事件：status / delta / done / error。"""
    cfg = cfg or load_config()
    if not segments:
        raise SummaryError("当前没有可供总结的字幕内容，请先提取字幕或点击「下载音频并转文字」。")

    client, model, temperature = _build_openai_client(cfg)
    tpl_id = template_id or cfg.get("summary_template") or "detailed"
    c_prompt = custom_prompt if custom_prompt is not None else cfg.get("custom_prompt", "")
    system_prompt = _resolve_system_prompt(tpl_id, c_prompt)

    timestamped = segments_to_timestamped_text(segments)
    meta_block = (
        f"视频标题：{video.get('title', '')}\n"
        f"UP主：{video.get('owner_name', '')}\n"
        f"BV号：{video.get('bvid', '')}\n"
        f"时长：{format_duration_cn(int(video.get('duration') or 0))}\n"
    )
    if video.get("desc"):
        meta_block += f"简介：{str(video.get('desc'))[:300]}\n"

    # 超长字幕自动分段 Map-Reduce
    if len(timestamped) > MAX_SINGLE_PASS_CHARS:
        chunks = _split_lines_into_chunks(timestamped)
        partial_notes: list[str] = []
        for idx, chunk in enumerate(chunks, start=1):
            yield {"type": "status", "message": f"字幕较长，正在分段提炼第 {idx}/{len(chunks)} 段..."}
            chunk_resp = client.chat.completions.create(
                model=model,
                temperature=temperature,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "你是视频内容提炼助手。请保留关键时间戳，将给定字幕片段整理为信息密集的中文要点笔记，"
                            "不遗漏核心观点、步骤、案例和关键数据。"
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"{meta_block}\n这是第 {idx}/{len(chunks)} 段字幕：\n\n{chunk}",
                    },
                ],
            )
            part_text = (chunk_resp.choices[0].message.content or "").strip() if chunk_resp.choices else ""
            partial_notes.append(f"### 分段 {idx}\n{part_text}")

        yield {"type": "status", "message": "分段提炼完成，正在整合最终结构化总结..."}
        final_user_content = (
            f"{meta_block}\n以下是按时间顺序分段提炼的视频详细笔记，请整合为一份完整、连贯的最终总结：\n\n"
            + "\n\n".join(partial_notes)
        )
    else:
        yield {"type": "status", "message": f"正在调用 {model} 生成总结..."}
        final_user_content = f"{meta_block}\n以下是完整带时间戳的视频字幕：\n\n{timestamped}"

    full_parts: list[str] = []
    stream = client.chat.completions.create(
        model=model,
        temperature=temperature,
        stream=True,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": final_user_content},
        ],
    )
    for chunk in stream:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta
        piece = getattr(delta, "content", None) or ""
        if piece:
            full_parts.append(piece)
            yield {"type": "delta", "text": piece}

    yield {"type": "done", "summary": "".join(full_parts).strip(), "model": model}


def generate_summary(
    video: dict[str, Any],
    segments: list[dict[str, Any]],
    template_id: str | None = None,
    custom_prompt: str | None = None,
    cfg: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """非流式获取完整总结（供 CLI 或同步接口使用）。"""
    summary = ""
    used_model = ""
    for event in stream_summary_events(video, segments, template_id, custom_prompt, cfg):
        if event["type"] == "done":
            summary = event["summary"]
            used_model = event["model"]
    return summary, used_model


def build_markdown_document(
    video: dict[str, Any],
    segments: list[dict[str, Any]],
    summary: str = "",
    source: str = "",
    model: str = "",
    include_transcript: bool = True,
) -> str:
    """组装结构化 Markdown 文档（含 YAML Frontmatter + 总结 + 完整字幕）。"""
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    title = str(video.get("title") or video.get("bvid") or "未命名视频").replace('"', '\\"')
    bvid = str(video.get("bvid") or "")
    page = int(video.get("page") or 1)
    author = str(video.get("owner_name") or "未知UP主").replace('"', '\\"')
    url = str(video.get("url") or f"https://www.bilibili.com/video/{bvid}")
    duration_str = format_duration_cn(int(video.get("duration") or 0))
    src_safe = str(source or "B站字幕").replace('"', '\\"')

    lines = [
        "---",
        f'title: "{title}"',
        f'bvid: "{bvid}"',
        f"page: {page}",
        f'author: "{author}"',
        f'url: "{url}"',
        f'duration: "{duration_str}"',
        f'source: "{src_safe}"',
        f'model: "{model}"',
        f'saved_at: "{now_str}"',
        "---",
        "",
        f"# {video.get('title') or bvid}",
        "",
        f"- **UP 主**：{video.get('owner_name') or '未知UP主'}",
        f"- **视频链接**：[{url}]({url})",
        f"- **视频时长**：{duration_str}" + (f"（P{page}）" if len(video.get("pages") or []) > 1 else ""),
        f"- **字幕来源**：{source or 'B站字幕'}（共 {len(segments)} 条）",
        f"- **保存时间**：{now_str}",
        "",
    ]

    if summary.strip():
        lines.extend([
            "## AI 内容总结",
            "",
            summary.strip(),
            "",
        ])

    if include_transcript and segments:
        lines.extend([
            "## 完整带时间戳字幕",
            "",
            segments_to_timestamped_text(segments),
            "",
        ])

    return "\n".join(lines)


def _get_save_dir(cfg: dict[str, Any] | None = None, custom_save_dir: str | Path | None = None) -> Path:
    if custom_save_dir and str(custom_save_dir).strip():
        save_dir = Path(str(custom_save_dir).strip()).expanduser()
    else:
        cfg = cfg or load_config()
        save_dir = Path(cfg.get("save_dir") or DEFAULT_SAVE_DIR).expanduser()
    save_dir.mkdir(parents=True, exist_ok=True)
    return save_dir


def find_existing_bvids(target_dir: str | Path) -> set[str]:
    """扫描指定目录中已保存的 .md 文件，提取已有 BV 号集合用于断点跳过。"""
    directory = Path(str(target_dir)).expanduser()
    if not directory.exists():
        return set()
    bv_re = re.compile(r"(BV[0-9A-Za-z]{10})")
    found: set[str] = set()
    for p in directory.glob("*.md"):
        m = bv_re.search(p.name)
        if m:
            found.add(m.group(1))
    return found


def save_note(
    video: dict[str, Any],
    segments: list[dict[str, Any]],
    summary: str = "",
    source: str = "",
    model: str = "",
    include_transcript: bool | None = None,
    save_srt: bool = False,
    cfg: dict[str, Any] | None = None,
    custom_save_dir: str | Path | None = None,
) -> dict[str, Any]:
    """将总结与字幕保存为本地 Markdown 文件（支持指定目录，可选同时保存 SRT）。"""
    cfg = cfg or load_config()
    save_dir = _get_save_dir(cfg, custom_save_dir=custom_save_dir)
    if include_transcript is None:
        include_transcript = bool(cfg.get("include_transcript_in_md", True))

    pub_ts = int(video.get("pubdate") or video.get("created") or 0)
    if pub_ts > 0:
        date_prefix = dt.datetime.fromtimestamp(pub_ts).strftime("%Y%m%d")
    else:
        date_prefix = dt.datetime.now().strftime("%Y%m%d")

    safe_title = sanitize_filename(str(video.get("title") or "bilibili"))
    bvid = str(video.get("bvid") or "video")
    page = int(video.get("page") or 1)
    pages = video.get("pages") or []
    part_suffix = f"_P{page}" if len(pages) > 1 else ""

    base_name = f"{date_prefix}_{safe_title}_{bvid}{part_suffix}"
    md_path = save_dir / f"{base_name}.md"
    content = build_markdown_document(
        video=video,
        segments=segments,
        summary=summary,
        source=source,
        model=model,
        include_transcript=include_transcript,
    )
    md_path.write_text(content, encoding="utf-8")

    srt_path_str = ""
    if save_srt and segments:
        srt_path = save_dir / f"{base_name}.srt"
        srt_path.write_text(segments_to_srt(segments), encoding="utf-8")
        srt_path_str = str(srt_path)

    return {
        "filename": md_path.name,
        "path": str(md_path),
        "srt_path": srt_path_str,
        "size": md_path.stat().st_size,
        "saved_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def write_batch_index(
    target_dir: str | Path,
    up_info: dict[str, Any],
    items: list[dict[str, Any]],
) -> Path:
    """在批量保存目录中生成/更新 00_视频索引汇总.md。"""
    save_dir = _get_save_dir(custom_save_dir=target_dir)
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    uname = up_info.get("uname") or "未知UP主"
    mid = up_info.get("mid") or ""
    space_url = up_info.get("space_url") or (f"https://space.bilibili.com/{mid}" if mid else "")

    status_labels = {
        "done": "已完成",
        "skipped_exists": "已跳过(已存在)",
        "skipped_no_sub": "无原生字幕",
        "error": "失败",
        "cancelled": "已取消",
        "pending": "未执行",
    }

    done_count = sum(1 for i in items if i.get("status") == "done")
    skip_exists = sum(1 for i in items if i.get("status") == "skipped_exists")
    no_sub = sum(1 for i in items if i.get("status") == "skipped_no_sub")
    err_count = sum(1 for i in items if i.get("status") == "error")

    lines = [
        f"# {uname} — B 站视频字幕批量汇总",
        "",
        f"- **UP 主**：{uname}" + (f"（UID: `{mid}`）" if mid else ""),
        f"- **主页链接**：[{space_url}]({space_url})" if space_url else "- **主页链接**：-",
        f"- **保存目录**：`{save_dir}`",
        f"- **更新时间**：{now_str}",
        f"- **处理统计**：总计 {len(items)} 条 ｜ 成功 {done_count} ｜ 已存在跳过 {skip_exists} ｜ 无原生字幕 {no_sub} ｜ 失败 {err_count}",
        "",
        "| # | 发布日期 | 视频标题 | BV号 | 时长 | 来源 / 状态 | 本地文件 |",
        "|---:|---|---|---|---|---|---|",
    ]

    for idx, it in enumerate(items, start=1):
        created = int(it.get("created") or 0)
        date_str = dt.datetime.fromtimestamp(created).strftime("%Y-%m-%d") if created > 0 else "-"
        title = str(it.get("title") or it.get("bvid") or "").replace("|", "\\|")
        bvid = str(it.get("bvid") or "")
        url = str(it.get("url") or f"https://www.bilibili.com/video/{bvid}")
        dur = str(it.get("length") or format_timestamp(float(it.get("duration") or 0)))
        st = status_labels.get(it.get("status", ""), it.get("status", ""))
        src = it.get("source") or it.get("message") or st
        src = str(src).replace("|", "\\|")
        fname = str(it.get("saved_filename") or "")
        file_col = f"[{fname}](./{fname})" if fname else "-"
        lines.append(f"| {idx} | {date_str} | [{title}]({url}) | `{bvid}` | {dur} | {src} | {file_col} |")

    lines.append("")
    index_path = save_dir / "00_视频索引汇总.md"
    index_path.write_text("\n".join(lines), encoding="utf-8")
    return index_path


def _parse_frontmatter(text: str) -> dict[str, str]:
    meta: dict[str, str] = {}
    if not text.startswith("---"):
        return meta
    parts = text.split("---", 2)
    if len(parts) < 3:
        return meta
    for line in parts[1].splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        meta[k.strip()] = v.strip().strip('"').strip("'")
    return meta


def list_saved_notes(cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """列出本地已保存的 Markdown 笔记（按修改时间倒序）。"""
    save_dir = _get_save_dir(cfg)
    items: list[dict[str, Any]] = []
    for path in sorted(save_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            head = path.read_text(encoding="utf-8")[:1500]
            meta = _parse_frontmatter(head)
            stat = path.stat()
            items.append(
                {
                    "filename": path.name,
                    "path": str(path),
                    "title": meta.get("title") or path.stem,
                    "bvid": meta.get("bvid", ""),
                    "author": meta.get("author", ""),
                    "source": meta.get("source", ""),
                    "saved_at": meta.get("saved_at")
                    or dt.datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                    "size": stat.st_size,
                }
            )
        except Exception:
            continue
    return items


def _resolve_safe_note_path(filename: str, cfg: dict[str, Any] | None = None) -> Path:
    save_dir = _get_save_dir(cfg).resolve()
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise SummaryError("非法文件名。")
    target = (save_dir / filename).resolve()
    if target.parent != save_dir or not target.exists():
        raise SummaryError("未找到该保存文件。")
    return target


def read_saved_note(filename: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    target = _resolve_safe_note_path(filename, cfg)
    content = target.read_text(encoding="utf-8")
    meta = _parse_frontmatter(content)
    return {
        "filename": target.name,
        "path": str(target),
        "meta": meta,
        "content": content,
    }


def delete_saved_note(filename: str, cfg: dict[str, Any] | None = None) -> bool:
    target = _resolve_safe_note_path(filename, cfg)
    target.unlink()
    return True
