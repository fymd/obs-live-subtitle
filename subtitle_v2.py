"""
OBS 实时字幕工具 v2 — tinyasr 流式版

功能：
- SSE 推送 + 临时/定稿字幕
- tinyasr 流式识别（官方 WASM / wasmtime，轻量低延迟）
- 可选繁转简
- 幻听词黑名单过滤
- 上下文热词偏置提升专有名词识别
- 网页设置面板（字号/颜色/位置），localStorage 持久化
- 云端翻译双语字幕（DeepL / OpenAI 兼容）
"""

import json
import os
import queue
import threading
import time
import sys

import sounddevice as sd
from flask import Flask, Response

from subtitle_stream import SubtitleSession
from translator import Translator
from tinyasr_engine import TinyAsrEngine

# ===== 可以改的设置 =====
_BASE_DIR = os.path.dirname(sys.executable) if getattr(sys, 'frozen', False) else os.path.dirname(os.path.abspath(__file__))
MODEL_DIR = os.path.join(_BASE_DIR, 'models')  # 自动下载 tinyasr.wasm / zh.tzf / silero_vad.onnx
LANGUAGE = 'zh'
SAMPLE_RATE = 16000
BEAM = 1                      # 1=贪心最快；想再提质可设 0（默认 4，约 2 倍耗时）
LOW_CPU = True                # True 最快；改 False 会增加全上下文重解码（热词/标点更稳）
NATIVE_THREADS = 4            # 仅使用原生 tinyasr.dll 时生效；WASM 为单线程
EOU_THRESHOLD = 0.5           # tinyasr 轮次结束概率超过此值即定稿
MAX_UTTERANCE = 12            # 一句话最长多少秒，超过强制定稿
INPUT_DEVICE = None           # None=系统默认；建议用 WASAPI 麦克风或「立体声混音」直采电脑声音
PORT = 5000

# 识别增强
ENABLE_T2S = True             # 繁体转简体（需要 opencc-python-reimplemented）
# 热词偏置：填入主播名、游戏名、品牌名、行话，空格或逗号分隔；title 权重最高
CONTEXT_TITLE = ''
CONTEXT_CAPTION = ''
CONTEXT_DESCRIPTION = ''
CONTEXT_SCORE = 1.5           # 偏置强度（<=0 用默认 1.5）
TINYASR_DLL = None            # 可选：原生 tinyasr.dll 路径；留空用官方 WASM
BLOCK_WORDS = [               # 幻听词黑名单，命中则不显示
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

# 云端翻译（双语字幕）
ENABLE_TRANSLATE = True
TRANSLATE_PROVIDER = 'deepl'          # 'deepl' | 'openai'
TRANSLATE_API_KEY = ''                # 或环境变量 DEEPL_API_KEY / OPENAI_API_KEY
TRANSLATE_TARGET = 'EN'               # DeepL: EN / JA / KO ...
# OpenAI 兼容时可用：
OPENAI_BASE_URL = 'https://api.openai.com/v1'
OPENAI_MODEL = 'gpt-4o-mini'
TRANSLATE_ON_PARTIAL = False          # True=临时字幕也翻译（费额度）；False=仅定稿翻译
# ========================

# 可选：繁转简
_cc = None
if ENABLE_T2S:
    try:
        from opencc import OpenCC
        _cc = OpenCC('t2s')
    except ImportError:
        print('[警告] 未安装 opencc-python-reimplemented，跳过繁转简。可执行: pip install opencc-python-reimplemented')

_translator = Translator(
    provider=TRANSLATE_PROVIDER,
    api_key=TRANSLATE_API_KEY,
    target_lang=TRANSLATE_TARGET,
    openai_base_url=OPENAI_BASE_URL,
    openai_model=OPENAI_MODEL,
) if ENABLE_TRANSLATE else None

audio_q = queue.Queue()
out_q = queue.Queue()
subscribers = []
sub_lock = threading.Lock()


def clean(text: str) -> str:
    """过滤黑名单，可选繁转简。返回空字符串表示丢弃。"""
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


def emit(kind, text, translation=''):
    """把一条字幕推送给所有 SSE 订阅者。"""
    msg = json.dumps(
        {'type': kind, 'text': text, 'translation': translation},
        ensure_ascii=False,
    )
    with sub_lock:
        for q in subscribers:
            q.put(msg)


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
        emit(kind, text, translation)


def audio_callback(indata, frames, time_info, status):
    audio_q.put(indata[:, 0].copy())


def recognize_loop(stream):
    while True:
        try:
            chunk = audio_q.get(timeout=0.2)
        except queue.Empty:
            stream.tick()
            continue
        # 防止识别跟不上时音频无限堆积
        while audio_q.qsize() > 30:
            try:
                audio_q.get_nowait()
            except queue.Empty:
                break
        stream.push(chunk)
        stream.tick()


app = Flask(__name__)

PAGE = r'''
<!doctype html>
<html><head><meta charset="utf-8">
<style>
  html, body {
    margin: 0; background: transparent; overflow: hidden;
    font-family: var(--font-family, 'Microsoft YaHei', '微软雅黑', sans-serif);
  }
  #wrap {
    position: fixed;
    left: var(--x, 50%);
    bottom: var(--bottom, 40px);
    transform: translateX(-50%);
    display: flex; justify-content: center; padding: 0 60px;
    pointer-events: none;
    z-index: 10;
  }
  #sub {
    position: relative;
    max-width: 1500px;
    overflow: hidden;
    display: flex; flex-direction: column; justify-content: flex-end; gap: 0.15em;
    text-align: center;
    line-height: var(--line-height, 1.3);
    word-break: break-all;
    font-weight: bold;
    font-family: var(--font-family, 'Microsoft YaHei', '微软雅黑', sans-serif);
    padding: 0.16em 0.55em;
    border-radius: 0.22em;
    background: rgba(0, 0, 0, var(--bg-opacity, 0.55));
    box-shadow: 0 2px 14px rgba(0, 0, 0, 0.35);
    pointer-events: auto;
    cursor: grab;
    transition: opacity 0.6s;
  }
  #sub:active { cursor: grabbing; }
  #sub.empty { display: none; }
  body.editing #sub.empty { display: flex; min-width: 180px; min-height: 1.3em; }
  body.editing #sub, #sub:hover {
    outline: 2px dashed rgba(255, 224, 138, 0.9);
    outline-offset: 4px;
  }
  #resize {
    display: none;
    position: absolute; right: 2px; bottom: 2px;
    width: 18px; height: 18px; cursor: nwse-resize;
    background: linear-gradient(135deg, transparent 50%, #ffe08a 50%, #ffe08a 65%,
                transparent 65%, transparent 75%, #ffe08a 75%, #ffe08a 90%, transparent 90%);
  }
  body.editing #resize, #sub:hover #resize { display: block; }
  #sub .orig {
    font-size: var(--font-size, 46px);
    color: var(--color, #ffffff);
    text-shadow:
      var(--stroke, 2px) var(--stroke, 2px) calc(var(--stroke, 2px) * 2) var(--stroke-color, #000),
      calc(var(--stroke, 2px) * -1) calc(var(--stroke, 2px) * -1) calc(var(--stroke, 2px) * 2) var(--stroke-color, #000),
      var(--stroke, 2px) calc(var(--stroke, 2px) * -1) calc(var(--stroke, 2px) * 2) var(--stroke-color, #000),
      calc(var(--stroke, 2px) * -1) var(--stroke, 2px) calc(var(--stroke, 2px) * 2) var(--stroke-color, #000);
  }
  #sub .trans {
    font-size: calc(var(--font-size, 46px) * 0.72);
    color: var(--trans-color, #ffe08a);
    text-shadow:
      var(--stroke, 2px) var(--stroke, 2px) calc(var(--stroke, 2px) * 2) var(--stroke-color, #000),
      calc(var(--stroke, 2px) * -1) calc(var(--stroke, 2px) * -1) calc(var(--stroke, 2px) * 2) var(--stroke-color, #000),
      var(--stroke, 2px) calc(var(--stroke, 2px) * -1) calc(var(--stroke, 2px) * 2) var(--stroke-color, #000),
      calc(var(--stroke, 2px) * -1) var(--stroke, 2px) calc(var(--stroke, 2px) * 2) var(--stroke-color, #000);
    opacity: 0.95;
  }
  #sub.partial { opacity: 0.85; }
  #sub.fade { opacity: 0; }
  body.editing #sub.fade { opacity: 1; }

  #hotzone {
    position: fixed; top: 0; right: 0; width: 90px; height: 90px;
    z-index: 9998; pointer-events: auto;
  }
  #panel {
    position: fixed; top: 12px; right: 12px; z-index: 9999;
    background: rgba(0,0,0,0.75); color: #eee; padding: 12px 14px;
    border-radius: 8px; font-size: 13px; min-width: 220px;
    pointer-events: auto; display: none;
  }
  #panel.open { display: block; }
  #panel label { display: flex; justify-content: space-between; align-items: center; margin: 6px 0; gap: 8px; }
  #panel input[type="range"] { width: 120px; }
  #panel input[type="color"] { width: 36px; height: 24px; border: none; background: none; padding: 0; }
  #panel select { width: 120px; background: #222; color: #eee; border: 1px solid #555; border-radius: 4px; }
  #panel button {
    background: #333; color: #eee; border: 1px solid #666;
    border-radius: 5px; padding: 5px 10px; cursor: pointer; font-size: 12px;
  }
  #panel button:hover { background: #555; }
  #toggle {
    position: fixed; top: 12px; right: 12px; z-index: 10000;
    background: rgba(0,0,0,0.5); color: #fff; border: none;
    width: 32px; height: 32px; border-radius: 6px; cursor: pointer;
    font-size: 16px; opacity: 0; pointer-events: none; transition: opacity 0.15s;
  }
  body.editing #toggle, #hotzone:hover + #toggle, #toggle:hover {
    opacity: 1; pointer-events: auto;
  }
  #toggle:hover { background: rgba(0,0,0,0.75); }
</style></head>
<body>
<div id="hotzone"></div>
<button id="toggle" title="字幕设置">⚙</button>
<div id="panel">
  <div style="font-weight:bold;margin-bottom:6px;">字幕样式（可视化编辑）</div>
  <label>字体 <select id="fontFamily">
    <option value="'Microsoft YaHei','微软雅黑',sans-serif">微软雅黑</option>
    <option value="SimHei,'黑体',sans-serif">黑体</option>
    <option value="SimSun,'宋体',serif">宋体</option>
    <option value="'Source Han Sans SC','Noto Sans CJK SC',sans-serif">思源黑体</option>
    <option value="sans-serif">系统默认</option>
  </select></label>
  <label>字号 <input type="range" id="fontSize" min="18" max="120" value="46"></label>
  <label>文字色 <input type="color" id="color" value="#ffffff"></label>
  <label>译文色 <input type="color" id="transColor" value="#ffe08a"></label>
  <label>描边色 <input type="color" id="strokeColor" value="#000000"></label>
  <label>描边粗 <input type="range" id="stroke" min="0" max="8" value="2"></label>
  <label>背景深 <input type="range" id="bgOpacity" min="0" max="90" value="55"></label>
  <label>底边距 <input type="range" id="bottom" min="0" max="400" value="40"></label>
  <label>最大行数 <input type="range" id="maxLines" min="1" max="4" value="2"></label>
  <div style="display:flex;gap:8px;margin-top:10px;">
    <button id="centerBtn" type="button">水平居中</button>
    <button id="resetBtn" type="button">恢复默认</button>
  </div>
  <div style="margin-top:8px;opacity:0.75;font-size:11px;line-height:1.5;">
    拖拽字幕移动 · 拖右下角改字号 · 双击字幕打开面板<br>设置保存在本机浏览器
  </div>
</div>
<div id="wrap"><div id="sub"><div class="orig"></div><div class="trans"></div><div id="resize" title="拖拽调整字号"></div></div></div>
<script>
  const wrap = document.getElementById('wrap');
  const el = document.getElementById('sub');
  const resize = document.getElementById('resize');
  const elOrig = el.querySelector('.orig');
  const elTrans = el.querySelector('.trans');
  const root = document.documentElement;
  const panel = document.getElementById('panel');
  const toggle = document.getElementById('toggle');
  const hotzone = document.getElementById('hotzone');
  let timer = null;
  let settings = null;

  const DEFAULTS = {
    fontFamily: "'Microsoft YaHei','微软雅黑',sans-serif",
    fontSize: 46,
    color: '#ffffff',
    transColor: '#ffe08a',
    strokeColor: '#000000',
    stroke: 2,
    bgOpacity: 55,
    x: 50,
    bottom: 40,
    maxLines: 2,
  };
  const FIELDS = Object.keys(DEFAULTS);
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));

  function loadSettings() {
    try {
      const s = JSON.parse(localStorage.getItem('obs-sub-settings') || '{}');
      return { ...DEFAULTS, ...s };
    } catch (e) {
      return { ...DEFAULTS };
    }
  }

  function apply(s) {
    settings = s;
    root.style.setProperty('--font-family', s.fontFamily);
    root.style.setProperty('--font-size', s.fontSize + 'px');
    root.style.setProperty('--color', s.color);
    root.style.setProperty('--trans-color', s.transColor);
    root.style.setProperty('--stroke-color', s.strokeColor);
    root.style.setProperty('--stroke', s.stroke + 'px');
    root.style.setProperty('--bg-opacity', (Number(s.bgOpacity) / 100).toFixed(2));
    root.style.setProperty('--x', Number(s.x) + '%');
    root.style.setProperty('--bottom', s.bottom + 'px');
    root.style.setProperty('--max-lines', s.maxLines);
    root.style.setProperty('--line-height', '1.3em');
    FIELDS.forEach(id => {
      const node = document.getElementById(id);
      if (node && document.activeElement !== node) node.value = s[id];
    });
  }

  function save() {
    localStorage.setItem('obs-sub-settings', JSON.stringify(settings));
  }

  function setEditing(on) {
    panel.classList.toggle('open', on);
    document.body.classList.toggle('editing', on);
  }
  toggle.addEventListener('click', () => setEditing(!panel.classList.contains('open')));
  el.addEventListener('dblclick', (e) => { e.stopPropagation(); setEditing(true); });
  document.addEventListener('dblclick', (e) => {
    if (!panel.contains(e.target) && !el.contains(e.target)) setEditing(false);
  });

  FIELDS.forEach(id => {
    const node = document.getElementById(id);
    if (!node) return;
    node.addEventListener('input', () => {
      const s = { ...settings };
      s[id] = node.tagName === 'SELECT' ? node.value
            : (node.type === 'range' ? +node.value : node.value);
      apply(s);
      save();
    });
  });
  document.getElementById('centerBtn').addEventListener('click', () => {
    apply({ ...settings, x: 50 }); save();
  });
  document.getElementById('resetBtn').addEventListener('click', () => {
    apply({ ...DEFAULTS }); save();
  });

  // 拖拽字幕框移动位置
  el.addEventListener('pointerdown', (e) => {
    if (e.button !== 0 || e.target.closest('#resize')) return;
    e.preventDefault();
    const start = {
      cx: e.clientX, cy: e.clientY,
      xPx: Number(settings.x) / 100 * innerWidth,
      bottom: Number(settings.bottom),
    };
    el.setPointerCapture(e.pointerId);
    const onMove = (ev) => {
      const x = clamp((start.xPx + ev.clientX - start.cx) / innerWidth * 100, 5, 95);
      const bottom = clamp(start.bottom - (ev.clientY - start.cy), 0, innerHeight - el.offsetHeight);
      apply({ ...settings, x: Math.round(x * 10) / 10, bottom: Math.round(bottom) });
    };
    const onUp = () => {
      el.removeEventListener('pointermove', onMove);
      el.removeEventListener('pointerup', onUp);
      save();
    };
    el.addEventListener('pointermove', onMove);
    el.addEventListener('pointerup', onUp);
  });

  // 拖右下角调整字号
  resize.addEventListener('pointerdown', (e) => {
    e.stopPropagation(); e.preventDefault();
    const start = { cx: e.clientX, cy: e.clientY, fontSize: Number(settings.fontSize) };
    resize.setPointerCapture(e.pointerId);
    const onMove = (ev) => {
      const delta = ((ev.clientX - start.cx) + (ev.clientY - start.cy)) / 3;
      apply({ ...settings, fontSize: Math.round(clamp(start.fontSize + delta, 18, 120)) });
    };
    const onUp = () => {
      resize.removeEventListener('pointermove', onMove);
      resize.removeEventListener('pointerup', onUp);
      save();
    };
    resize.addEventListener('pointermove', onMove);
    resize.addEventListener('pointerup', onUp);
  });

  apply(loadSettings());

  function connect() {
    const es = new EventSource('/stream');
    es.onmessage = (e) => {
      const m = JSON.parse(e.data);
      clearTimeout(timer);
      elOrig.textContent = m.text || '';
      elTrans.textContent = m.translation || '';
      el.className = (m.text || m.translation) ? (m.type === 'partial' ? 'partial' : '') : 'empty';
      if (m.type === 'final') {
        timer = setTimeout(() => { el.classList.add('fade'); }, 3000);
      }
    };
    es.onerror = () => { es.close(); setTimeout(connect, 1000); };
  }
  connect();
</script></body></html>
'''


@app.route('/')
def index():
    return PAGE


@app.route('/stream')
def stream():
    q = queue.Queue()
    with sub_lock:
        subscribers.append(q)

    def gen():
        try:
            while True:
                try:
                    yield 'data: ' + q.get(timeout=15) + '\n\n'
                except queue.Empty:
                    yield ': keepalive\n\n'
        finally:
            with sub_lock:
                if q in subscribers:
                    subscribers.remove(q)

    return Response(gen(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache'})


if __name__ == '__main__':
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
    try:
        with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype='float32',
                            blocksize=int(SAMPLE_RATE * 0.1),
                            device=INPUT_DEVICE, callback=audio_callback):
            print('字幕页面已启动：http://127.0.0.1:%d' % PORT)
            print('提示：页面右上角 ⚙ 可调字号/颜色/位置（OBS 里也可临时打开）')
            app.run(host='127.0.0.1', port=PORT, threaded=True)
    except KeyboardInterrupt:
        pass
    finally:
        stream.finish()
        engine.close()
