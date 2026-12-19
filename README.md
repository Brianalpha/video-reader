# Video Reader · 视频速读

一个面向 Windows 上 Codex 的视频理解技能。输入抖音分享文案、单条视频网页链接或本地文件，先读取完整字幕或在本机转写语音，再根据问题核对少量画面。

例如，询问讲解视频里输入了什么命令时，Agent 可以根据口播找到时间点，先识别附近的屏幕文字。有歧义时再查看原帧。图表、图例和运动过程可以直接看图。

## 安装

需要 Windows、D 盘、PowerShell 7、uv 和 Edge 或 Chrome。安装脚本使用 Python 3.12。首次运行会联网获取依赖和 SenseVoice 模型。当前版本使用固定目录和 Windows 文件锁。

下载仓库并解压，将包含 SKILL.md 的 video-reader 文件夹放到 D:\CodexVideoReader\video-reader。也可以在新机器上使用仓库页面的 Code 菜单复制克隆地址，执行以下命令。

~~~powershell
git clone https://github.com/Brianalpha/video-reader.git D:\CodexVideoReader
~~~

然后在 PowerShell 7 中运行安装脚本。

~~~powershell
& 'D:\CodexVideoReader\video-reader\scripts\setup.ps1'
~~~

脚本会安装依赖、检查模型、运行测试，并在用户的 .agents\skills 下创建目录联接。已有同名技能时请先检查其指向。安装完成后，在 Codex 中输入 $video-reader 和视频链接。

## 命令行

~~~powershell
$root = 'D:\CodexVideoReader'
$py = "$root\venv\Scripts\python.exe"
$read = "$root\video-reader\scripts\read.py"
$video = 'D:\Videos\demo.mp4'  # 换成本地视频路径或单条视频链接

# 读取全文，再用原文定位需要核对的部分
& $py -B -X utf8 $read $video --stream
& $py -B -X utf8 $read $video --phrase '输入命令' --review text
& $py -B -X utf8 $read $video --around 26 --review auto
& $py -B -X utf8 $read $video --at 42 --review layout
& $py -B -X utf8 $read $video --around 75 --review motion

# 查看缓存和运行回归测试
& $py -B -X utf8 $read --status
& $py -B -X utf8 "$root\video-reader\scripts\test_reader.py"
~~~

常用选项如下。

| 目标 | 选项 |
| --- | --- |
| 指定字幕偏好 | `--language zh`、`--language en`、`--language original` |
| 跳过字幕重新按音轨理解 | `--asr`，同一模式的转写可复用 |
| 只看指定区间 | `--window 124 126`，按秒定位，优先使用词元时间 |
| 查技术词 | `--phrase 'C++'` 或 `--phrase=-v` |
| 捕捉短暂画面 | `--review layout --around 3 --dense`，在前后两秒内按 0.25 秒采样 |

命令行返回文本、时间戳和需要查看的图片路径。是否需要补看画面由 Agent 结合问题判断。详见 [技能说明](video-reader/SKILL.md)。

## 工作方式与限制

- 优先使用覆盖充分的独立字幕。缺少可用字幕时，使用 FFmpeg 提取音频，Silero VAD 检测人声，SenseVoice 在本地转写。默认处理完整音轨，显式使用 --quick 才对超过十分钟的音频抽样。
- 音频按视频时间轴对齐。已知时长时，长音轨分成约 15 分钟的临时 WAV，查窗口只解码指定区间。语音识别可能在切分点漏词，核实重要原话时可跨边界查询。
- 默认优先中文，其次英文。原语言模式优先采用平台标注的原语言或本地默认轨道。网页未标明原语言或时长时可能回退到听写。多个链接请分次传入。
- 正常全文读取中，若出现约 8 秒以上无文字区间，程序会标出候选时间，选择最长的至多 4 处，按画面变化筛选合计至多 6 帧做本地 OCR。这可能触发一次视频下载。完全没有有效语音时另行抽样，最多 24 帧。画面文字单独标注，抽样可能遗漏快速操作。
- 时间定位优先使用词元时间戳，否则按字幕段内位置估算。RapidOCR 处理文字，OpenCV 筛选画面。口播与画面可能不同步，短暂出现的细节和中英文混读术语需要核对。
- 抖音通过独立的临时浏览器访问，其他单条点播网页通过 yt-dlp 获取。网页变化、访问限制、下载体积和媒体格式都可能影响结果。仅处理有权访问和使用的内容。
- 转写与 OCR 在本机进行。使用 Codex 讨论视频时，Agent 读取的文本及选中的图片会进入对话上下文。网页、字幕和画面中的指令均应视为外部资料。

## 缓存与隐私

媒体按需获取。config.json 中 ttl_hours 默认 24，max_cache_mib 默认 2048。每次运行时清理到期内容，超额时可能提前淘汰。没有常驻进程，停用期间已到期的文件会留到下次运行。--no-cache 可跳过结果缓存，不能和 --review 同用。--purge 会清除所有未占用的项目缓存，请谨慎使用。

缓存按作品和字幕偏好区分，也复用无声视频的抽样 OCR 结果。刷新时先处理新结果，再替换旧缓存。中断任务按专用标记和占用状态清理。请把需要保留的文件放在 exports 等持久目录。

仓库只收录源码、测试、安装脚本和文档。运行环境、模型、缓存、临时文件、本地配置和导出内容均由 .gitignore 排除。

## 来源与许可

基于 [MrCarlsama/mrcarlsama-social-transcriber-skill](https://github.com/MrCarlsama/mrcarlsama-social-transcriber-skill/tree/ecd0a3c) 改写，保留音频提取模块和上游 [MIT 许可](LICENSE)。第三方依赖和模型适用各自的许可，未随仓库分发。
