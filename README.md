# OBS 实时字幕工具（tinyasr 流式版）

基于 [tinyasr](https://github.com/dkaraush/tinyasr) 的轻量本地实时中文字幕工具。默认运行官方 INT4 量化 Zipformer 流式模型（WASM + wasmtime，免 Rust/CUDA 环境），支持浏览器源与 obs-websocket 两种显示方式，并支持云端 API 双语字幕。

## 功能特点

- 流式语音识别（中文，tinyasr INT4 Zipformer）：逐块喂入音频、commit/partial/eou 事件驱动，内置 Silero VAD 与轮次结束检测
- 轻量化：中文模型 35.5 MiB（解压后 ~48 MiB），运行时约 120 MiB 内存；无需 Rust / MSVC / CUDA
- 本地运行识别，不上传音频
- 临时字幕 + 定稿字幕
- 繁体转简体、幻听词过滤、提示词增强
- **云端翻译双语字幕**（DeepL / OpenAI 兼容）
- 浏览器版：可视化编辑（拖拽字幕移动、拖右下角改字号、双击打开设置面板调字体/颜色/描边/背景/行数）+ 原文/译文双行，设置保存在浏览器；直播输出时编辑框自动隐藏
- WebSocket 版：直接更新 OBS 文本源（可双源）
- 翻译在独立线程执行，不阻塞识别
- 可选原生 tinyasr.dll 多线程加速（设置 `TINYASR_DLL` 环境变量）

## 快速开始

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

首次运行会自动下载并解压模型到 `models/`（`tinyasr.wasm`、`zh.tzf`、`silero_vad.onnx`），无需手动准备。

### 2. 配置翻译（可选）

在脚本顶部，或使用环境变量：

```bash
# DeepL（推荐，免费额度约 50 万字符/月）
export DEEPL_API_KEY='你的DeepL密钥'   # Free 版密钥以 :fx 结尾

# 或 OpenAI 兼容
export OPENAI_API_KEY='sk-...'
```

脚本内也可直接写：

```python
ENABLE_TRANSLATE = True
TRANSLATE_PROVIDER = 'deepl'   # 或 'openai'
TRANSLATE_API_KEY = ''         # 留空则读环境变量
TRANSLATE_TARGET = 'EN'        # EN / JA / KO ...
```

### 3. 运行

#### 方式 A：浏览器源

```bash
python subtitle_v2.py
```

- 访问 http://127.0.0.1:5000
- OBS 添加浏览器源，URL 填上述地址
- 原文白字 + 译文黄字双行显示

#### 方式 B：obs-websocket

1. OBS：工具 → WebSocket 服务器设置 → 启用并设密码
2. 添加文本源，命名为 `字幕`；双语时可再加 `字幕翻译`
3. 配置 `subtitle_ws.py` 中的 `OBS_PASSWORD`、`TEXT_SOURCE_NAME` 等
4. 运行：

```bash
python subtitle_ws.py
```

## 配置说明

| 参数 | 说明 |
|------|------|
| MODEL_DIR | 模型目录，默认 `models`，首次运行自动下载 |
| BEAM | 全上下文重解码 beam：`1` 贪心最快，`0` 用默认 4 |
| LOW_CPU | True 降低重解码频率，节省 CPU |
| EOU_THRESHOLD | 轮次结束概率阈值（默认 0.5），超过即定稿 |
| MAX_UTTERANCE | 一句话最长秒数，超过强制定稿（默认 12） |
| CONTEXT_TITLE / CAPTION / DESCRIPTION / SCORE | 热词偏置（替代 initial_prompt），title 权重最高，填主播名、游戏名等 |
| REPLACEMENTS | 识别后零耗时纠错映射，如 `{'皮蛋': 'PIDAN'}` |
| TINYASR_DLL | 可选原生动态库路径；留空使用官方 WASM |
| NATIVE_THREADS | 仅原生库生效的线程数（WASM 固定单线程） |
| ENABLE_TRANSLATE | 是否开启云端翻译 |
| TRANSLATE_PROVIDER | `deepl` 或 `openai` |
| TRANSLATE_API_KEY | API 密钥（优先环境变量） |
| TRANSLATE_TARGET | 目标语言，如 EN、JA、KO |
| TRANSLATE_ON_PARTIAL | 临时字幕是否也翻译（费额度） |
| TEXT_SOURCE_NAME | OBS 中文文本源名称 |
| TRANSLATION_SOURCE_NAME | OBS 译文文本源（空则合并到一行） |

## 准确率调优（速度优先）

默认配置 `BEAM=1, LOW_CPU=True` 是速度最优档：6.8 秒中文测试音频处理耗时约 3.4 秒（RTF ≈ 0.5，约 2× realtime），首字约 0.12 秒。在本地实测中，即使把音频降到低音量并叠加噪声/除 BGM，这一档仍能做到 CER=0；把 beam 提到 4 只会让耗时翻倍（RTF ≈ 1.0）而未见准确率收益。因此建议按下面顺序提升，而不要一上来就加大 beam：

1. **零耗时（优先做）**
   - **热词偏置**：把主播名、游戏名、品牌名、行话填入 `CONTEXT_TITLE`（权重最高），次要词放 `CONTEXT_CAPTION` / `CONTEXT_DESCRIPTION`。例如 `CONTEXT_TITLE = '张三 原神 崩坏星穹铁道 星铁'`。
   - **固定词纠错**：`REPLACEMENTS` 里写常见错字/同音词映射，识别后再替换，零推理开销。
   - **改善输入源**：优先用 WASAPI 麦克风或在 Windows 开启麦克风增强/降噪；给游戏声音加字幕时，用「立体声混音」或虚拟音频直接采集电脑声音，避免「外放 → 麦克风」二次拾音带来的回声与失真。可用 `python -m sounddevice` 查看设备编号后填 `INPUT_DEVICE`。
   - **断句阈值**：字幕被过早截断可调高 `EOU_THRESHOLD`（如 0.7）；长句被强拆可调高 `MAX_UTTERANCE`。
2. **轻微加档（仍保持实时）**：`LOW_CPU = False` 增加全上下文重解码频率，热词偏置与标点更稳，实测 RTF ≈ 0.74（约 1.35× realtime）。
3. **质量优先档（CPU 有余量）**：`BEAM = 0`（默认 beam=4）+ `LOW_CPU = False`，RTF ≈ 1.0，实时性明显下降，仅在安静、术语密集场景按需开启。
4. **原生多线程**：自行编译 tinyasr 的 `tinyasr.dll` 放到 `models\`，可启用 `NATIVE_THREADS` 多线程，在不牺牲质量的前提下进一步降延迟。

## 打包成 exe

Windows 用户可直接运行仓库中的 `build_windows.bat`，或阅读 [build_exe.md](build_exe.md)。

```bat
build_windows.bat
```

产物在 `dist\\obs-live-subtitle\\` 与 `dist\\obs-live-subtitle-ws\\`，请分发**整个文件夹**。模型首次运行自动下载到运行目录下的 `models\\`（约 38 MiB 下载），不打进包。

## 项目结构

```
obs-live-subtitle/
├── tinyasr_engine.py    # tinyasr 引擎（WASM/wasmtime 默认，可选原生 DLL）
├── subtitle_stream.py   # commit/partial/eou 事件 → 字幕事件适配
├── subtitle_v2.py       # 浏览器源版 + 双语（tinyasr 流式）
├── subtitle_ws.py       # WebSocket 版 + 双语（tinyasr 流式）
├── subtitle.py          # 第一版（历史参考，faster-whisper 轮询）
├── translator.py        # 云端翻译模块
├── build_windows.bat    # Windows 一键打包
├── build_exe.md         # 打包说明
├── requirements.txt
├── README.md
└── docs/
```

## 路线图

- [x] tinyasr 流式识别（WASM / 可选原生库）
- [x] SSE 临时/定稿字幕
- [x] 简繁、提示词、幻听过滤
- [x] 网页样式设置
- [x] obs-websocket 集成
- [x] 云端翻译双语字幕
- [x] 打包说明与脚本
- [ ] 原生 OBS 插件（长期）

## 注意事项

- 识别在本地完成；仅翻译文本会发往云端 API。
- 代码 MIT，tinyasr 库与模型 Apache-2.0（分发时请保留其 LICENSE/NOTICE；模型训练语料 YODAS v3 为 CC BY 3.0）。
- 请遵守各直播平台内容规范与 API 服务条款。
- API Key 请勿提交到公开仓库，建议用环境变量。

## 许可

MIT License
