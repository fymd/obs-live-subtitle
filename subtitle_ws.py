"""
OBS 实时字幕工具 — WebSocket 版（tinyasr 流式）

通过 obs-websocket 直接更新 OBS 文本源，无需浏览器源。
识别后端使用 tinyasr 官方 WASM 流式模型（轻量、低延迟）。

前置条件：
1. OBS 28+，工具 → WebSocket 服务器设置 → 启用，并设置密码
2. 在当前场景添加一个「文本 (GDI+)」或「文本 (FreeType 2)」源，记住源名称
3. pip install -r requirements.txt

用法：
  python subtitle_ws.py
"""

import queue
import os
import threading
import time
import sys

import sounddevice as sd

try:
    import obsws_python as obs
except ImportError:
    raise SystemExit(
        '请先安装: pip install obsws-python\n'
        '并确认 OBS 已启用 WebSocket 服务器（工具 → WebSocket 服务器设置）'
    )

# ===== 可以改的设置 =====
_BASE_DIR = os.path.dirname(sys.executable) if getattr(sys, 'frozen', False) else os.path.dirname(os.path.abspath(__file__))
MODEL_DIR = os.path.join(_BASE_DIR, 'models')  # 自动下载 tinyasr.wasm / zh.tzf / silero_vad.onnx
LANGUAGE = 'zh'
SAMPLE_RATE = 16000
BEAM = 1                      # 1=贪心最快；想再提质可设 0（默认 4，约 2 倍耗时）
LOW_CPU = True                # True 最快；改 False 会增加全上下文重解码（热词/标点更稳）
NATIVE_THREADS = 4            # 仅使用原生 tinyasr.dll 时生效；WASM 为单线程
EOU_THRESHOLD = 0.5
MAX_UTTERANCE = 12
INPUT_DEVICE = None           # None=系统默认；建议用 WASAPI 麦克风或「立体声混音」直采电脑声音

# 识别增强
ENABLE_T2S = True
# 热词偏置：填入主播名、游戏名、品牌名、行话，空格或逗号分隔；title 权重最高
CONTEXT_TITLE = ''
CONTEXT_CAPTION = ''
CONTEXT_DESCRIPTION = ''
CONTEXT_SCORE = 1.5           # 偏置强度（<=0 用默认 1.5）
TINYASR_DLL = None            # 可选：原生 tinyasr.dll 路径；留空用官方 WASM
BLOCK_WORDS = [
    '谢谢观看',
    '字幕由',
    '请不吝点赞',
    '订阅',
    '点赞',
    '打赏',
]
# 识别后纠错映射（零耗时，命中即替换；适合固定专名/口头禅）
REPLACEMENTS = {
    # '原神': '原神',
}

# 云端翻译（双语）
ENABLE_TRANSLATE = True
TRANSLATE_PROVIDER = 'deepl'          # 'deepl' | 'openai'
TRANSLATE_API_KEY = ''                # 或环境变量 DEEPL_API_KEY / OPENAI_API_KEY
TRANSLATE_TARGET = 'EN'
OPENAI_BASE_URL = 'https://api.openai.com/v1'
OPENAI_MODEL = 'gpt-4o-mini'
TRANSLATE_ON_PARTIAL = False

# OBS WebSocket
OBS_HOST = 'localhost'
OBS_PORT = 4455
OBS_PASSWORD = ''                 # 在 OBS「工具 → WebSocket 服务器设置」里设置的密码
TEXT_SOURCE_NAME = '字幕'         # 中文文本源名称
TRANSLATION_SOURCE_NAME = '字幕翻译'  # 译文文本源，留空则合并到中文源（原文\\n译文）
CLEAR_AFTER_SEC = 3.0             # 定稿后多少秒清空文本（0 = 不自动清空）
# ========================

from translator import Translator
from tinyasr_engine import TinyAsrEngine
from subtitle_stream import SubtitleSession

_cc = None
if ENABLE_T2S:
    try:
        from opencc import OpenCC
        _cc = OpenCC('t2s')
    except ImportError:
        print('[警告] 未安装 opencc-python-reimplemented，跳过繁转简')

_translator = Translator(
    provider=TRANSLATE_PROVIDER,
    api_key=TRANSLATE_API_KEY,
    target_lang=TRANSLATE_TARGET,
    openai_base_url=OPENAI_BASE_URL,
    openai_model=OPENAI_MODEL,
) if ENABLE_TRANSLATE else None

audio_q = queue.Queue()
out_q = queue.Queue()
ws_client = None
_clear_timer = None
_timer_lock = threading.Lock()
_clear_gen = 0


def clean(text: str) -> str:
    """过滤黑名单，可选繁转简与热词纠错。"""
    if not text:
        return ''
    if any(b in text for b in BLOCK_WORDS):
        return ''
    if _cc is not None:
        text = _cc.convert(text)
    for wrong, right in REPLACEMENTS.items():
        if wrong in text:
            text = text.replace(wrong, right)
    return text.strip()


def set_obs_text(text: str, translation: str = ''):
    """更新 OBS 文本源内容。"""
    global ws_client, _clear_gen
    if ws_client is None:
        return
    try:
        if TRANSLATION_SOURCE_NAME:
            ws_client.set_input_settings(
                name=TEXT_SOURCE_NAME,
                settings={'text': text},
                overlay=True,
            )
            ws_client.set_input_settings(
                name=TRANSLATION_SOURCE_NAME,
                settings={'text': translation},
                overlay=True,
            )
        else:
            combined = text
            if translation:
                combined = f'{text}\n{translation}'
            ws_client.set_input_settings(
                name=TEXT_SOURCE_NAME,
                settings={'text': combined},
                overlay=True,
            )
        if text:
            _clear_gen += 1  # 新字幕到达，旧清空线程自动失效
    except Exception as e:
        print(f'[OBS] 更新文本失败: {e}')


def publish(kind, text):
    """交给翻译工作线程处理，避免网络请求阻塞识别线程。"""
    out_q.put((kind, text))


def translation_worker():
    while True:
        kind, text = out_q.get()
        text = clean(text)
        if not text:
            continue
        translation = ''
        if _translator and _translator.enabled:
            if kind == 'final' or TRANSLATE_ON_PARTIAL:
                translation = _translator.translate(text)
        set_obs_text(text, translation)
        if kind == 'final':
            schedule_clear()


def schedule_clear():
    """定稿后延迟清空。"""
    global _clear_gen
    if CLEAR_AFTER_SEC <= 0:
        return
    _clear_gen += 1
    gen = _clear_gen

    def _clear():
        time.sleep(CLEAR_AFTER_SEC)
        if gen == _clear_gen:
            set_obs_text('', '')

    threading.Thread(target=_clear, daemon=True).start()


def audio_callback(indata, frames, time_info, status):
    audio_q.put(indata[:, 0].copy())


def recognize_loop(stream):
    while True:
        try:
            chunk = audio_q.get(timeout=0.2)
        except queue.Empty:
            stream.tick()
            continue
        while audio_q.qsize() > 30:
            try:
                audio_q.get_nowait()
            except queue.Empty:
                break
        stream.push(chunk)
        stream.tick()


def connect_obs():
    global ws_client
    print(f'正在连接 OBS WebSocket {OBS_HOST}:{OBS_PORT} ...')
    try:
        ws_client = obs.ReqClient(
            host=OBS_HOST,
            port=OBS_PORT,
            password=OBS_PASSWORD or '',
            timeout=5,
        )
        try:
            resp = ws_client.get_input_settings(TEXT_SOURCE_NAME)
            print(f'已连接，文本源「{TEXT_SOURCE_NAME}」就绪')
            return True
        except Exception:
            print(f'[警告] 找不到名为「{TEXT_SOURCE_NAME}」的输入源。')
            print('请在 OBS 当前场景添加文本源，并把 TEXT_SOURCE_NAME 改成完全一致的名称。')
            return True
    except Exception as e:
        print(f'连接 OBS 失败: {e}')
        print('请检查：')
        print('  1. OBS 已启动')
        print('  2. 工具 → WebSocket 服务器设置 → 已启用')
        print('  3. 端口与密码与脚本中 OBS_PORT / OBS_PASSWORD 一致')
        return False


if __name__ == '__main__':
    if not connect_obs():
        raise SystemExit(1)

    engine = TinyAsrEngine(
        model_dir=MODEL_DIR,
        lang=LANGUAGE,
        beam=BEAM,
        low_cpu=LOW_CPU,
        threads=NATIVE_THREADS,
        dll_path=TINYASR_DLL,
        context={
            'title': CONTEXT_TITLE,
            'caption': CONTEXT_CAPTION,
            'description': CONTEXT_DESCRIPTION,
            'score': CONTEXT_SCORE,
        },
    )
    stream = SubtitleSession(
        engine,
        on_partial=lambda t: publish('partial', t),
        on_final=lambda t: publish('final', t),
        eou_threshold=EOU_THRESHOLD,
        max_utterance=MAX_UTTERANCE,
    )
    threading.Thread(target=translation_worker, daemon=True).start()
    threading.Thread(target=recognize_loop, args=(stream,), daemon=True).start()
    print(f'识别已启动（tinyasr 流式），将更新 OBS 文本源「{TEXT_SOURCE_NAME}」')
    print('按 Ctrl+C 退出')

    try:
        with sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype='float32',
            blocksize=int(SAMPLE_RATE * 0.1),
            device=INPUT_DEVICE,
            callback=audio_callback,
        ):
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        print('\n已退出')
    finally:
        stream.finish()
        engine.close()
        try:
            set_obs_text('', '')
        except Exception:
            pass
