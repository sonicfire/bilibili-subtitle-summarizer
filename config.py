"""配置管理模块：持久化本地设置、LLM 服务商预设与总结模板。"""

from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = PROJECT_DIR / "config.json"
DEFAULT_SAVE_DIR = PROJECT_DIR / "saved"
TEMP_DIR = PROJECT_DIR / ".tmp"

LLM_PRESETS: dict[str, dict[str, str]] = {
    "deepseek": {
        "name": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
    },
    "qwen": {
        "name": "通义千问 (DashScope)",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
    },
    "siliconflow": {
        "name": "硅基流动 (SiliconFlow)",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen2.5-72B-Instruct",
    },
    "moonshot": {
        "name": "Kimi (Moonshot)",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-32k",
    },
    "openai": {
        "name": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
    },
    "gemini": {
        "name": "Google Gemini (OpenAI兼容)",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "model": "gemini-2.5-flash",
    },
    "ollama": {
        "name": "本地 Ollama",
        "base_url": "http://localhost:11434/v1",
        "model": "qwen2.5:7b",
    },
    "custom": {
        "name": "自定义 OpenAI 兼容接口",
        "base_url": "",
        "model": "",
    },
}

ASR_CLOUD_PRESETS: dict[str, dict[str, str]] = {
    "groq": {
        "name": "Groq Whisper (极速)",
        "base_url": "https://api.groq.com/openai/v1",
        "model": "whisper-large-v3-turbo",
    },
    "siliconflow": {
        "name": "硅基流动 SenseVoice",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "FunAudioLLM/SenseVoiceSmall",
    },
    "openai": {
        "name": "OpenAI Whisper",
        "base_url": "https://api.openai.com/v1",
        "model": "whisper-1",
    },
    "custom": {
        "name": "自定义 ASR 接口",
        "base_url": "",
        "model": "",
    },
}

SUMMARY_TEMPLATES: dict[str, dict[str, str]] = {
    "detailed": {
        "name": "深度结构化总结",
        "description": "核心结论 + 时间轴分段要点 + 干货洞察 + 关键数据/金句",
        "prompt": (
            "你是一位专业的视频内容整理助手。请根据提供的 B 站视频元信息和带时间戳的字幕，输出一份清晰、高质量的中文 Markdown 总结。\n"
            "要求如下：\n"
            "1. **一句话核心结论**：高度概括视频最核心的主题与结论。\n"
            "2. **时间轴分段要点**：按视频逻辑结构分段，每段标注起止时间（如 `[00:00 - 03:20]`）并提炼关键内容。\n"
            "3. **核心观点与干货提炼**：以条目形式列出最有价值的观点、方法论、结论或事实数据。\n"
            "4. **关键细节 / 金句 / 数据**（如有）：摘录值得记住的案例、数字或原话。\n"
            "5. 严格忠于字幕内容，纠正明显的语音识别同音错字，但不要臆造字幕中未提及的事实。"
        ),
    },
    "concise": {
        "name": "极简要点速览",
        "description": "30 秒快速抓重点：核心结论 + 5~8 条精炼要点",
        "prompt": (
            "你是一位高效的速读助手。请根据 B 站视频字幕，用最精炼的中文 Markdown 输出一份速览笔记：\n"
            "1. **一句话看懂**（不超过 60 字）\n"
            "2. **核心要点**（5~8 条 bullet points，每条直奔重点，可附对应时间戳如 `[04:12]`）\n"
            "3. **结论 / 启发**（2~3 句话）\n"
            "要求语言克制精炼、去口水话，严禁编造内容。"
        ),
    },
    "study": {
        "name": "学习笔记 / 知识点拆解",
        "description": "适合教程、科普、课程视频，整理概念、步骤与易错点",
        "prompt": (
            "你是一位擅长整理学习笔记的助教。请将以下 B 站视频字幕整理为结构化的中文 Markdown 学习笔记：\n"
            "1. **主题与学习目标**\n"
            "2. **核心概念与术语解释**\n"
            "3. **详细步骤 / 知识框架**（按逻辑层次分点展开，必要时标出视频时间戳）\n"
            "4. **注意事项与常见误区**\n"
            "5. **复盘自测问题**（列出 3 个帮助回顾核心内容的问题）\n"
            "自动修复字幕中的明显错别字，保持准确、清晰、易复习。"
        ),
    },
    "custom": {
        "name": "自定义 Prompt",
        "description": "使用你自己填写的提示词要求进行总结",
        "prompt": "",
    },
}

DEFAULT_CONFIG: dict[str, Any] = {
    "bilibili_cookie": "",
    "llm_provider": "deepseek",
    "llm_base_url": os.getenv("OPENAI_BASE_URL", "https://api.deepseek.com/v1"),
    "llm_api_key": os.getenv("OPENAI_API_KEY", ""),
    "llm_model": os.getenv("OPENAI_MODEL", "deepseek-chat"),
    "llm_temperature": 0.3,
    "summary_template": "detailed",
    "custom_prompt": "",
    "asr_mode": "local",  # "local" (faster-whisper) or "cloud" (OpenAI-compatible ASR)
    "whisper_model": "small",  # tiny / base / small / medium / large-v3-turbo
    "whisper_device": "auto",  # auto / cuda / cpu
    "whisper_language": "zh",  # zh / auto / en / ja
    "hf_endpoint": "https://hf-mirror.com",
    "asr_cloud_provider": "groq",
    "asr_cloud_base_url": "https://api.groq.com/openai/v1",
    "asr_cloud_api_key": "",
    "asr_cloud_model": "whisper-large-v3-turbo",
    "save_dir": str(DEFAULT_SAVE_DIR),
    "auto_save_after_summary": False,
    "include_transcript_in_md": True,
}


def mask_secret(secret: str) -> str:
    """对密钥/Cookie 做脱敏展示。"""
    if not secret:
        return ""
    s = secret.strip()
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}{'*' * min(12, len(s) - 8)}{s[-4:]}"


def load_config() -> dict[str, Any]:
    """加载配置文件，缺失字段以默认值补齐。"""
    cfg = deepcopy(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            with CONFIG_FILE.open("r", encoding="utf-8-sig") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if k in cfg:
                        cfg[k] = v
        except Exception:
            pass

    # 若配置文件中未填，尝试回退环境变量
    if not cfg["llm_api_key"]:
        for env_key in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "DASHSCOPE_API_KEY", "SILICONFLOW_API_KEY"):
            val = os.getenv(env_key, "").strip()
            if val:
                cfg["llm_api_key"] = val
                break

    if not cfg["save_dir"]:
        cfg["save_dir"] = str(DEFAULT_SAVE_DIR)
    Path(cfg["save_dir"]).mkdir(parents=True, exist_ok=True)
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    return cfg


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    """合并更新配置并写入 config.json。

    对密钥类字段：仅当明确传入字符串（且不是脱敏占位）或明确传 clear_* 标志时更新。
    """
    cfg = load_config()

    secret_fields = ("bilibili_cookie", "llm_api_key", "asr_cloud_api_key")
    for field in secret_fields:
        clear_flag = updates.get(f"clear_{field}", False)
        if clear_flag:
            cfg[field] = ""
        elif field in updates:
            val = str(updates[field] or "").strip()
            if val:
                cfg[field] = val

    normal_fields = [k for k in DEFAULT_CONFIG if k not in secret_fields]
    for field in normal_fields:
        if field in updates:
            val = updates[field]
            if field == "llm_temperature":
                try:
                    val = max(0.0, min(1.5, float(val)))
                except (TypeError, ValueError):
                    continue
            elif field in ("auto_save_after_summary", "include_transcript_in_md"):
                val = bool(val)
            elif field == "save_dir":
                val = str(val or "").strip() or str(DEFAULT_SAVE_DIR)
            else:
                val = str(val or "").strip()
            cfg[field] = val

    Path(cfg["save_dir"]).mkdir(parents=True, exist_ok=True)
    with CONFIG_FILE.open("w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    return cfg


def get_public_config(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """返回适合发送给前端展示的配置（敏感字段脱敏）。"""
    cfg = cfg or load_config()
    pub = deepcopy(cfg)
    pub["has_bilibili_cookie"] = bool(cfg.get("bilibili_cookie"))
    pub["bilibili_cookie_masked"] = mask_secret(cfg.get("bilibili_cookie", ""))
    pub["bilibili_cookie"] = ""

    pub["has_llm_api_key"] = bool(cfg.get("llm_api_key"))
    pub["llm_api_key_masked"] = mask_secret(cfg.get("llm_api_key", ""))
    pub["llm_api_key"] = ""

    pub["has_asr_cloud_api_key"] = bool(cfg.get("asr_cloud_api_key"))
    pub["asr_cloud_api_key_masked"] = mask_secret(cfg.get("asr_cloud_api_key", ""))
    pub["asr_cloud_api_key"] = ""

    pub["llm_presets"] = LLM_PRESETS
    pub["asr_cloud_presets"] = ASR_CLOUD_PRESETS
    pub["summary_templates"] = SUMMARY_TEMPLATES
    return pub
