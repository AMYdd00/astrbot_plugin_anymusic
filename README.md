# AnyMusic

[![AstrBot](https://img.shields.io/badge/AstrBot-Plugin-blue)](https://github.com/AstrBotDevs/AstrBot)
[![License](https://img.shields.io/badge/License-AGPLv3-green)](LICENSE)
[![Version](https://img.shields.io/badge/version-1.1.3-blueviolet)](CHANGELOG.md)

## 简介

AstrBot 全平台音乐插件。自动识别主流音乐平台分享链接与 QQ 分享卡片，解析歌曲元数据，生成 Apple Music 风格流光毛玻璃信息卡片，并通过 `yt-dlp` 多维评分 + LLM 智能选歌下载高质量音频。

## 功能特点

### 支持的平台

| 平台 | 解析方式 |
|------|---------|
| Spotify（含 `spotify.link` / `spoti.fi` 短链） | oEmbed API + 单次 HTML meta / JSON-LD 补充 |
| Apple Music（含 `zh-cn` 区域与无 slug 链接） | HTML `<title>` + JSON-LD |
| YouTube Music | yt-dlp `--dump-json` |
| YouTube | yt-dlp `--dump-json` |
| SoundCloud | yt-dlp `--dump-json` |
| Bilibili 音频 (`/audio/au\d+`) | yt-dlp `--dump-json` |
| 网易云音乐（含 `/#/song`、`y.music.163.com/m/song`、`163cn.tv`） | 歌曲详情 API（含封面/专辑/时长/发行日）+ HTML 回退 |
| QQ 音乐（含 `c.y.qq.com` / `c6.y.qq.com` 短链） | HTML `<title>` 通用解析 + 缩略图回退 |
| 酷狗音乐 | HTML `<title>` 专用清洗解析 |
| 酷我音乐 | HTML `<title>` 通用解析 |
| 咪咕音乐 | HTML `<title>` 通用解析 |
| 汽水音乐 | HTML `<title>` 通用解析 |

> Bilibili 仅识别纯音频链接 (`/audio/au\d+`)，不会拦截普通视频 (`/video/`)。
>
> 支持直接发送链接，也支持 QQ / OneBot 小程序 JSON / XML 音乐分享卡片自动提取链接。

### 核心特性

- ✅ **流光毛玻璃信息卡片** — 全幅封面氛围模糊背景 + 折射磨砂玻璃内卡 + 2x 超采样高光描边 + 像素级居中平台胶囊徽章 + 动态垂直居中排版 + 黑胶质感兜底封面（无白角纯 RGB PNG）
- ✅ **纯净 yt-dlp 架构** — 单次搜索直出元数据与音频候选，点歌/识歌不再重复调用两次 yt-dlp
- ✅ **智能变体过滤与官方音源加权** — 结合歌名、轨道名、歌手与频道（`- Topic` 官方音频加分），中英文上下文感知惩罚翻唱/伴奏/纯音乐/Live 等非原曲版本
- ✅ **LLM 智能选歌** — 仅在存在多个接近高分候选时调用 LLM 二次把关，并展示歌手/频道与时长辅助决策
- ✅ **QQ 分享卡片识别** — 自动解析 JSON/XML 分享卡片内的音乐链接（兼容 `\/` 与 `&amp;` 转义）
- ✅ **网易云详情 API** — 修复 `/#/song?id=...` 锚点导致抓到首页的问题，直接获取高清封面、专辑、时长与发行日期
- ✅ **语音识歌** — 发送语音并说"识歌""这是什么歌"，LLM 自动调用 ACRCloud 听歌识曲后下载（需配置密钥）
- ✅ **LLM 点歌** — 说「我想听夜曲」「放一首晴天」，支持独立 `llm_tool_mode` 配置（仅语音 / 图片+语音 / 都发送）
- ✅ **跨平台字体** — 自动并发安全下载 Noto Sans SC 字体（原子写入），Windows/Linux/macOS 均完美渲染中英文
- ✅ **安全文件命名** — 内部下载使用 `run_tag_%(id)s` 避免并发冲突与超长文件名错误，发送时展示清洗后的 `歌名 - 歌手.ext`
- ✅ **跨平台兼容** — 不支持语音的平台自动回退到文件发送；临时音频与卡片在 `finally` 中安全清理

### 消息平台兼容性

| 平台适配器 | 图片卡片 | 语音(Record) | 文件(File) | 备注 |
|------|:---:|:---:|:---:|------|
| aiocqhttp | 支持 | 支持 | 支持 | QQ 完整支持（含分享卡片） |
| qq_official | 支持 | 支持 | 支持 | 官方 QQ 机器人 |
| telegram | 支持 | 支持 | 支持 | 完整支持 |
| discord | 支持 | 不支持 | 支持 | 语音自动降级为文件 |
| kook | 支持 | 部分 | 支持 | 语音自动降级为文件 |
| slack | 支持 | 不支持 | 支持 | 语音自动降级为文件 |
| dingtalk | 支持 | 不支持 | 部分 | 语音自动降级为文件 |
| lark | 支持 | 不支持 | 支持 | 语音自动降级为文件 |
| mattermost | 支持 | 不支持 | 支持 | 语音自动降级为文件 |
| satori | 取决于后端 | 取决于后端 | 取决于后端 | 协议能力由后端实现决定 |

## 安装

### 方法一：插件市场安装

1. 打开 AstrBot WebUI 管理面板
2. 进入「插件市场」
3. 搜索 `astrbot_plugin_anymusic` 或 `AnyMusic`
4. 点击安装

### 方法二：手动安装

```bash
cd AstrBot/data/plugins
git clone https://github.com/AMYdd00/astrbot_plugin_anymusic.git
pip install -r astrbot_plugin_anymusic/requirements.txt
```

### 前置依赖

| 依赖 | 用途 |
|------|------|
| `yt-dlp` | YouTube / SoundCloud / Bilibili 音频搜索、元数据提取与下载 |
| `ffmpeg` | 音频格式转换（mp3 / m4a / opus） |
| `beautifulsoup4` | HTML / JSON-LD 解析 |
| `aiohttp` | 异步 HTTP 请求 |
| `Pillow` | 流光毛玻璃信息卡片渲染 |
| `rapidfuzz` | 歌名/歌手模糊匹配评分 |
| `pyacrcloud` | ACRCloud 听歌识曲（语音识歌可选） |

## 配置说明

在 AstrBot WebUI → 插件管理 → AnyMusic → 配置：

| 配置项 | 类型 | 默认值 | 说明 |
|--------|------|--------|------|
| `proxy` | string | 空 | HTTP 代理地址，如 `http://127.0.0.1:7890` |
| `cookies_file` | string | 空 | 可选 YouTube Netscape `cookies.txt` 路径；留空自动检测 `data/plugin_data/music_share/cookies.txt`，受限时自动回退其他音源 |
| `netease_api_url` | string | 空 | 可选网易云 `CloudmusicApi` 地址（如 `http://host.docker.internal:2222`）；留空自动探测本机/宿主机 2222 端口，自动过滤 30 秒 VIP 试听 |
| `download_dir` | string | `data/music` | 临时下载目录 |
| `audio_format` | string | `mp3` | 音频格式 (`mp3` / `m4a` / `opus`) |
| `audio_quality` | int | `192` | 音频质量 (kbps)，64~320 |
| `max_file_size_mb` | int | `50` | 最大文件大小限制 (MB) |
| `search_timeout` | int | `30` | 搜索超时 (秒) |
| `match_threshold` | int | `97` | 时长匹配精度 (%)，97 表示允许 ±3% 偏差 |
| `llm_tool_mode` | string | `图片+语音` | LLM 点歌时发送方式：仅语音 / 图片+语音 / 都发送 |
| `send_mode` | string | `都发送` | 链接识别后发送方式：仅语音 / 仅文件 / 都发送 |
| `enabled_groups` | list | `[]` | 启用的群组，留空则所有群组生效 |
| `llm_search_enabled` | bool | `false` | 启用 LLM 智能选歌，从高分候选中二次选出最匹配版本 |
| `llm_search_provider` | string | 空 | 指定 LLM 提供商 ID，留空使用当前会话默认 |
| `enable_voice_recognition` | bool | `false` | 启用语音识歌 |
| `acrcloud_host` | string | 空 | ACRCloud 服务地址，如 `identify-ap-southeast-1.acrcloud.com` |
| `acrcloud_access_key` | string | 空 | ACRCloud Access Key |
| `acrcloud_access_secret` | string | 空 | ACRCloud Access Secret |

## 语音识歌（可选）

1. 访问 [ACRCloud 控制台](https://console.acrcloud.com) 注册账号并创建 **Audio & Music Recognition** 项目
2. 获取 `Access Key`、`Access Secret` 以及对应区域 Host 地址
3. 在插件配置页面填入以上参数并开启 `enable_voice_recognition`

## 工作原理

```
用户分享音乐链接 / QQ 分享卡片
    │
    ▼
提取 URL（支持 JSON/XML 卡片反转义）→ 平台路由表识别
    │
    ├─ Spotify → oEmbed + 单次 HTML/JSON-LD（支持短链重定向）
    ├─ Apple Music → HTML <title> + JSON-LD
    ├─ 网易云音乐 → 歌曲详情 API（含高清封面/专辑/时长/发行日）+ HTML 回退
    ├─ YouTube / YT Music / SoundCloud / Bili 音频 → yt-dlp --dump-json
    └─ 其他国内平台 → HTML <title> 解析 + 缩略图回退
    │
    ▼
渲染 Apple Music 风格流光毛玻璃信息卡片 → 发送图片
    │
    ▼
yt-dlp 搜索候选 (ytsearch5)
    │
    ├─ 综合评分：歌名/轨道/歌手/频道相似度 + 时长偏差
    ├─ 官方音源加分（- Topic / track / official audio）
    ├─ 中英文变体惩罚（伴奏/翻唱/纯音乐/Live，用户明确要求时不惩罚）
    └─ 可选 LLM 智能选歌（仅多高分候选时触发）
    │
    ▼
防冲突临时文件名下载 → 按配置发送语音/文件（展示清洗后的歌名-歌手）→ 自动清理
```

## 文件结构

```
astrbot_plugin_anymusic/
├── _conf_schema.json          # WebUI 配置定义
├── config.py                  # ConfigHelper
├── cover_card.py              # 流光毛玻璃信息卡片渲染 (PIL) + 并发安全字体下载
├── downloader.py              # yt-dlp 搜索、多维评分与安全下载
├── logo.png                   # 插件图标
├── main.py                    # 插件入口 + 单通道点歌/识歌流程
├── metadata.yaml              # 插件元数据
├── README.md                  # 本文件
├── requirements.txt           # 依赖列表
├── utils.py                   # URL/卡片提取 + 网易云 API + HTML 解析 + 有界缓存
└── parsers/
    ├── __init__.py
    ├── apple_music.py          # Apple Music 解析器
    └── spotify.py              # Spotify 解析器
```

## 更新日志

详见 [CHANGELOG.md](CHANGELOG.md)

## 作者

- [AMYdd00](https://github.com/AMYdd00)

## 相关链接

- [AstrBot](https://github.com/AstrBotDevs/AstrBot) - 一个易于上手的多平台 LLM 对话机器人框架
