# B站字幕提取与 AI 总结保存助手

输入 B 站视频 ID（BV 号 / AV 号 / 视频链接 / `b23.tv` 短链 / App 分享文案），优先直接提取 B 站原生 CC / AI 字幕；同时内置独立的 **「下载转文字」** 按钮，无原生字幕时可一键下载音频并本地或云端语音识别，最后支持 AI 结构化总结并保存为本地 Markdown / SRT 文件。

## 主要功能

1. **优先提取原生字幕（秒级）**
   - 自动解析 BV 号、AV 号、完整链接、分 P 参数（`?p=2`）、`b23.tv` 短链及分享文案。
   - 通过 B 站 WBI 官方接口直取 CC / AI 字幕，支持多语种轨道切换、分 P 切换、关键词搜索及时间戳跳转 B 站对应播放位置。
   - 设置中内置 **B 站手机扫码登录**（及手动 Cookie/SESSDATA），轻松解锁需要登录态的 AI 字幕。

2. **按需「下载转文字」按键**
   - 界面常驻独立 **「下载转文字」** 按钮；无原生字幕时也会高亮提示一键启动。
   - 优先使用 B 站 DASH 音频流直下（失败自动回退 `yt-dlp`），通过 `ffmpeg` 转为 16kHz 单声道音频。
   - 支持双语音识别引擎：
     - **本地 `faster-whisper`（默认，免费离线）**：自动优先 CUDA GPU，若缺少运行库平滑降级 CPU `int8`，支持实时进度条、实时片段预览和任务取消；内置 `hf-mirror.com` 镜像加速。
     - **云端 OpenAI 兼容 ASR API**（Groq Whisper / 硅基流动 SenseVoice / OpenAI Whisper 等），超长音频自动分片转写合并。

3. **AI 总结与保存管理**
   - 兼容所有 OpenAI 接口模型（一键预设：DeepSeek、通义千问、硅基流动、Kimi、OpenAI、Gemini、本地 Ollama）。
   - 内置 3 套总结模板（深度结构化总结、极简要点速览、学习笔记）及自定义 Prompt；超长字幕自动分段 Map-Reduce 汇总；支持 SSE 流式输出和在线编辑。
   - 一键 **「总结并保存」** 或 **「保存笔记」**，输出含 YAML Frontmatter、视频元信息、AI 总结与完整时间戳字幕的 Markdown 文件到 `saved/` 目录（可自定义为 Obsidian 笔记库目录），支持同时导出 `.srt` / `.txt` 与历史记录抽屉检索回看。

4. **UP 主全量视频批量提取与指定目录保存**
   - 顶部切换至 **「UP主批量提取」**，支持输入 UP 主 **昵称、UID 或主页链接**，自动搜索并分页拉取 UP 主全部投稿（支持按最新/播放/收藏排序、关键词过滤、拉取数量上限及勾选部分视频）。
   - 三种批量处理策略：
     - **字幕优先，无字幕自动下载转文字**（推荐）
     - **仅提取 B 站原生字幕**（结束后可一键对无字幕/失败项转文字）
     - **全部下载音频并转文字**
   - 支持 **指定任意本地保存目录**（含系统文件夹浏览弹窗与一键打开目录）、**跳过目录中已存在的 BV 号（断点续传）**、可选同时生成 AI 总结与 `.srt`，并自动在目标目录维护 `00_视频索引汇总.md`。

## 快速启动

### 方式一：Web 图形界面（推荐）
直接双击 `启动程序.bat`，或在终端运行：

```bash
python app.py
```

启动后会自动在浏览器打开 `http://127.0.0.1:5179`。

### 方式二：命令行模式（CLI）

```bash
# 单视频：提取原生字幕并保存 Markdown
python cli.py BV1xx411c7mD

# 单视频：下载音频转文字 + AI 总结 + 同时保存 SRT
python cli.py BV1xx411c7mD --transcribe --summarize --srt

# UP 主批量：按昵称/UID/主页链接自动搜索全部视频，字幕优先无字幕自动转文字，保存到指定目录
python cli.py --up "影视飓风" --out "D:\B站笔记\影视飓风" --mode auto --limit 20

# UP 主批量：仅提取原生字幕并导出 SRT
python cli.py --up 946974 --out "D:\B站笔记\影视飓风" --mode subtitle-only --srt

# UP 主批量：全部下载音频转文字并同时 AI 总结
python cli.py --up https://space.bilibili.com/946974 --out "D:\B站笔记\影视飓风" --mode transcribe-all --summarize
```

## 依赖说明

本机若需重新安装依赖：

```bash
pip install -r requirements.txt
```

音频下载转文字功能需要系统 PATH 中包含 `ffmpeg`（可选 `yt-dlp` 作为下载回退）。
