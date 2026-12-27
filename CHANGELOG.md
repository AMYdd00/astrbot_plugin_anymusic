# CHANGELOG

## [1.1.3] - 2026-12-28

### Added
- **多音源并发搜索与自动回退池**：并发检索 **网易云 `CloudmusicApi`**（可配置或自动探测 `:2222` 端口，严格过滤 VIP 30 秒试听片段）+ **YouTube `--flat-playlist`** + **Bilibili Web Search API**（自动预热 `buvid3` Cookie 解决 HTTP 412），主音源池均不可用时懒加载 **SoundCloud** 回退。
- **核心关键词清洗 (`_build_core_query`)**：自动去掉 `(feat. ...)` 等修饰词与副歌手，大幅提升 B站/网易云/SoundCloud 检索命中率。
- **下载后 `ffprobe` 时长硬校验**：自动剔除截断音频（`<15s`），若时长与预期偏差超过 `max(10s, 10%)` 自动继续尝试队列中其他候选音源。
- **新增可选配置 `netease_api_url`**：支持手动指定或自动探测 `CloudmusicApi`。

### Fixed
- **修复 QQ 语音气泡显示时长不对的问题**：改为优先发送标准 MP3/M4A/OPUS `Record`（由协议端 `@luckylillia-dev/plugin-ffmpeg` 精确 `ffprobe` 读取时长并编码 SILK）；仅在协议端未装 FFmpeg 插件报错时自动回退到容器内置 SILK v3 直发。
- **修复单曲 URL 下载被 `--ignore-no-formats-error` 掩盖真实报错**：仅在多结果搜索下载时启用该参数，单曲 URL 准确抛出机器人验证/403 等真实原因。
- **严格化时长评分**：新增 ±4s 宽容阈值，对偏差超双倍的加速版/TV Size 额外惩罚 `-0.22`，避免 215s 加速版或 93s 短版压过原曲。

## [1.1.2] - 2026-12-28

### Fixed
- **修复 QQ / OneBot v11 语音发送报 `未安装或未启用 FFmpeg 插件`**：
  - AstrBot v4.30.5 的 `Record` 会将 MP3 原样发出（非 MP3 则转 WAV），导致未装 FFmpeg 插件的协议端（如 LuckyLilliaBot）直接拒收（`retcode=1200`）。
  - 现在插件在 `aiocqhttp` 下自动利用容器内 `ffmpeg` + `pysilk`/`pilk` 异步预编码为 **原生 Tencent SILK v3（`\x02#!SILK_V3`）** 后直发，协议端零依赖即可发出原生 QQ 语音。
- **修复语音发送失败时自动回退文件逻辑失效**：
  - 将封面卡片与音频发送改为直接 `await event.send(...)` / `await event._dispatch_send(...)`，不再通过 `yield` 延迟抛出，使 `try...except` 真正捕获 `ActionFailed` 并在失败时自动回退发送音频文件（支持 `upload_group_file` / `upload_private_file` 二次兜底）。
- **移除卡片底部容易误解的静态红灰进度条**：改为对称渐隐玻璃细线与居中的 `ANYMUSIC · ASTRBOT` 水印。

## [1.1.1] - 2026-12-27

### Fixed
- **修复与 `astrbot_plugin_bangumi` 的 `ImageDraw.textbbox` 补丁冲突**：`bangumi` 全局 monkey-patch 了 `PIL.ImageDraw.ImageDraw.textbbox` 返回 float 坐标，导致 `cover_card.py` 调用 `Image.new(...)` 抛出 `'float' object cannot be interpreted as an integer`。改为直接优先调用 `font.getbbox()` 并将所有尺寸/坐标显式转为 `int`。
- **修复 `yt-dlp` 搜索在无 JS 运行时环境下返回空结果**：`ytsearch5 --dump-json` 在 `VISIONOS` 回退模式下顶层 `duration` 为 `null`，导致所有候选被 `if dur <= 0: continue` 丢弃。改为 `--flat-playlist --dump-json` 秒级返回完整时长与缩略图元数据。
- **新增 YouTube 机器人验证自动多音源回退**：当 YouTube 要求登录验证或返回 403 且未配置 cookies 时，自动并发搜索 **SoundCloud + Bilibili**（B站直连不走代理），按时长与歌名/歌手评分自动回退下载最佳匹配原曲。
- **新增可选 `cookies_file` 配置**：支持显式配置或自动检测 `data/plugin_data/music_share/cookies.txt`。
- **统一 LF 行尾**：新增 `.gitattributes` 并规范全部源码为 LF，避免 Windows 环境下产生双重空行。

## [1.1.0] - 2026-12-27

### Added
- **QQ / OneBot 分享卡片识别**：新增 `extract_music_url_from_event`，自动解析 JSON/XML 分享卡片内的音乐链接（兼容 `\/`、`&amp;` 等转义）
- **网易云详情 API**：新增 `parse_netease_song`，直接提取高清封面、专辑、时长与发行日期，支持 `y.music.163.com/m/song` 与 `163cn.tv` 短链
- **更多链接格式**：新增 `YOUTUBE_MUSIC` 平台标识，支持 Spotify `spotify.link` / `spoti.fi`、Apple Music `zh-cn` 与无 slug 链接、QQ 音乐 `c/c6.y.qq.com` 短链
- **黑胶质感兜底封面**：封面缺失或下载失败时自动渲染带品牌色氛围光晕与黑胶唱片纹理的高级默认封面
- **仓库卫生**：`.gitignore` 新增 `fonts/`，避免误提交运行时自动下载的 Noto Sans SC 字体

### Changed
- **全新 Apple Music 风格流光毛玻璃卡片 (`cover_card.py`)**：
  - 全幅封面模糊氛围背景 + 折射毛砂玻璃内卡 + 2x 超采样对角线高光描边 + 纯 RGB 不透明 PNG（杜绝移动端白角）
  - 修复平台胶囊徽章文字偏移不居中的问题：改用 `textbbox` 真实墨水边界精确计算像素级水平与垂直居中，并配备发光品牌色圆点（兼容英文大写与中文平台名）
  - 用 `ImageOps.fit` 1:1 居中裁剪与对称黑边裁剪替代旧版破坏性白底裁剪，避免 16:9 YouTube 封面被压扁
  - 移除“艺术家”冗余前缀，引入动态垂直居中排版、渐隐分割线、磨砂元数据标签胶囊与极简品牌进度条页脚
  - 字体下载增加 `asyncio.Lock` 与原子 `.tmp` 替换，防止并发重复下载或损坏字体文件
- **单通道点歌与识歌流程 (`main.py` / `downloader.py`)**：
  - 拆分 `select_candidate` 与 `download_candidate`，点歌与语音识歌不再重复运行两次 yt-dlp，封面信息与实际下载曲目 100% 一致
  - 下载临时文件改为 `{run_tag}_%(id)s.%(ext)s`，消除并发覆盖、特殊字符与超长文件名错误；发送附件时使用清洗后的 `歌名 - 歌手.ext`
  - 增强多维评分：综合歌名/轨道名/歌手/频道（去掉 `- Topic`），官方音源加分（`+0.06`），中英文上下文感知惩罚伴奏/翻唱/纯音乐/Live 等非原曲变体
  - 放宽 LLM 二次选歌候选窗口（仅在多高分候选时触发），提示词新增歌手/频道字段
  - 链接解析结果全部动态传递最新 `proxy`，封面卡片改为始终生成发送，临时卡片在 `finally` 中安全清理

### Fixed
- 修复网易云 `/#/song?id=...` 锚点在 HTTP 请求中被丢弃导致解析到首页的 bug
- 修复 `utils.py` 中 `_TITLE_CLEANERS` 全局替换下划线污染非酷狗平台歌名的 bug
- 修复 SoundCloud / Bilibili 音频在卡片中被误标为 `youtube` 的 bug
- 修复 `SpotifyParser` 在 oEmbed 失败时重复请求两次 HTML 页面的性能浪费
- 修复 `AppleMusicParser` / `SpotifyParser` 未兼容 JSON-LD 根节点为列表的问题
- 修复 `ResultCache` 无容量上限导致长期运行内存只增不减的问题
- 完善 `recognize_song` 关闭状态提示与 yt-dlp 详细错误归因（保留先前未提交改进）
- 更新 `metadata.yaml`、`_conf_schema.json` 与 `README.md`，清除已移除的 `spotdl` / 双引擎过时描述

## [1.0.5] - 2026-07-02

### Removed
- **完全移除 spotdl 依赖**：spotdl 搜索/下载 Spotify API 需要 Premium 订阅（403），从未能正常工作
- 移除 `spotify_client_id` / `spotify_client_secret` 等 spotdl 相关配置项
- 删除 `_ensure_spotdl_config`、`_spotdl_search`、双引擎竞速逻辑

### Changed
- **回归纯净 yt-dlp 架构**：搜索 `ytsearch3` → 匹配（LLM智能选歌/评分）→ 下载 `-x` 自动选编码
- 下载命令从 `--extract-audio --audio-format=mp3` 改为 `-x`，让 yt-dlp 自动选最佳音频编码
- 匹配评分简化为时长+标题 50:50（移除来源加权）

### Fixed
- 下载特定 YouTube ID 失败时自动 fallback 到 `ytsearch3:原始歌名+歌手` 搜索替代版本
- yt-dlp 搜索/下载均加 `--ignore-no-formats-error`，跳过已删除/受限视频

### Security
- 移除 `spotdl>=4.2,<4.5` 依赖及其子进程调用，减少攻击面

## [1.0.4] - 2026-06-25

### Fixed
- 修复 `cover_card.py` 艺术家行解包 bug 导致封面卡片不生成
- 修复语音识歌误触发问题（关键字匹配改为仅 @bot + 语音触发）
- 修复非 CQ 平台（QQ 官方）语音消息无法获取的问题
- 修复 `file_to_base64` 导入路径适配 AstrBot v4.25+
- 修复酷狗分享链接标题解析混乱（`_` → ` - `）
- 修复 spotdl 搜索超时向用户报错（改为静默跳过）

### Changed
- 链接提取改为两阶段：通用 URL 正则 + 平台路由表匹配，覆盖更多分享格式
- 语音缓存支持本地路径（兼容非 OneBot 平台）
- ACRCloud 识别启用 BOTH 模式 + rec_length=12 + 文本元数据回退
- `llm_search_provider` 配置项改为 `select_provider` 下拉选择
- `_resolve_song_info` 封面缺失时用 yt-dlp 搜索缩略图作为回退

## [1.0.3] - 2026-06-22

### Added
- 语音识歌 LLM 工具 `recognize_song`：用户说"识歌""这是什么歌"并发送语音，LLM 自动调用 ACRCloud 识曲下载
- 新增 `enable_voice_recognition`、`acrcloud_host`、`acrcloud_access_key`、`acrcloud_access_secret` 配置项

### Changed
- 语音识歌改为 LLM 工具调用，不再硬编码 @bot 触发，更灵活自然
- 依赖新增 `pyacrcloud` 和 `rapidfuzz`
- 插件描述更新

## [1.0.2] - 2026-06-21

### Added
- LLM 智能选歌：从候选音源中由 LLM 选出最匹配的版本，解决翻唱/原唱误匹配问题
- 新增 `llm_search_enabled` 和 `llm_search_provider` 配置项

### Changed
- 信息卡片艺术家排版优化：居中显示，自适应字号（30→18px），超长显示省略号
- 插件描述更新

### Fixed
- 艺术家名称过长时截断不美观的问题

## [1.0.1] - 2026-06-16

### Changed
- LLM 点歌工具支持独立发送模式配置（新增 `llm_tool_mode` 配置项）
- LLM 点歌时默认发送图片+语音而非仅语音
- 默认匹配精度从 99% 调整为 97%
- yt-dlp 版本要求提升至 >=2026.6

### Added
- 下载失败时返回详细的中文错误信息（反爬拦截、网络超时等）
- 网易云音乐 163cn.tv 短链接支持
- 汽水音乐（抖音旗下）平台支持

### Fixed
- Linux 容器内中文字体渲染问题（自动下载 Noto Sans SC）
- Apple Music 中区标题解析（支持书名号格式）
- spotdl 搜索参数错误导致双引擎完全失败

## [1.0.0] - 2026-05-08

### Added
- 初始发布
- 支持 Apple Music / Spotify 链接识别与元数据解析
- yt-dlp 搜索下载音频
- 磨砂玻璃风格信息卡片生成
- LLM 点歌工具