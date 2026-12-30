"""
tinyasr 流式识别引擎

默认使用 tinyasr 官方预编译 WASM（models/tinyasr.wasm）+ wasmtime，
无需 Rust / MSVC / CUDA 工具链；若存在原生动态库，则自动改用原生 C API
（支持 tinyasr_set_threads 多线程加速）。

模型文件首次运行自动下载并解压到 MODEL_DIR：
  zh.tzf, silero_vad.onnx, tinyasr.wasm

音频要求：16 kHz、单声道、float32、[-1, 1]（与 sounddevice 采集参数一致）。
"""

from __future__ import annotations

import ctypes
import gzip
import json
import os
import pathlib
import time
import urllib.request

import numpy as np

SAMPLE_RATE = 16000
BASE_URL = 'https://raw.githubusercontent.com/dkaraush/tinyasr/main/'
DOWNLOADS = {
    'tinyasr.wasm': 'web/tinyasr.wasm',
    'zh.tzf.gz': 'models/zh.tzf.gz',
    'silero_vad.onnx.gz': 'models/silero_vad.onnx.gz',
}


def ensure_assets(model_dir: str | os.PathLike) -> dict[str, pathlib.Path]:
    """确保 WASM 与解压后的中文模型就位，返回各文件路径。"""
    d = pathlib.Path(model_dir)
    d.mkdir(parents=True, exist_ok=True)
    for name, rel in DOWNLOADS.items():
        dest = d / name
        if dest.exists() and dest.stat().st_size > 0:
            continue
        url = BASE_URL + rel
        tmp = dest.with_suffix(dest.suffix + '.part')
        print(f'[tinyasr] 下载 {url} ...', flush=True)
        urllib.request.urlretrieve(url, tmp)
        tmp.replace(dest)
    for gz_name in ('zh.tzf.gz', 'silero_vad.onnx.gz'):
        gz = d / gz_name
        raw = d / gz_name[:-3]
        if raw.exists() and raw.stat().st_size > 0:
            continue
        print(f'[tinyasr] 解压 {gz_name} ...', flush=True)
        with gzip.open(gz, 'rb') as f:
            data = f.read()
        raw.write_bytes(data)
    return {
        'wasm': d / 'tinyasr.wasm',
        'asr': d / 'zh.tzf',
        'vad': d / 'silero_vad.onnx',
    }


class _ChunkFeeder:
    """把任意长度 PCM 按 tinyasr_chunk_ms 对齐后送进会话。"""

    chunk_ms: int
    _leftover: np.ndarray

    def _feed(self, pcm: np.ndarray, push_one) -> list[dict]:
        x = np.ascontiguousarray(pcm, dtype=np.float32).reshape(-1)
        if x.size == 0:
            return []
        if self._leftover.size:
            x = np.concatenate([self._leftover, x])
        chunk = max(1, int(SAMPLE_RATE * self.chunk_ms / 1000))
        events: list[dict] = []
        pos = 0
        while x.size - pos >= chunk:
            events.extend(push_one(x[pos:pos + chunk]))
            pos += chunk
        self._leftover = x[pos:].copy()
        return events


class TinyAsrWasm(_ChunkFeeder):
    """通过 wasmtime 运行官方 tinyasr.wasm 的 C API。"""

    def __init__(self, model_dir='models', lang='zh', beam=1, low_cpu=True,
                 threads=0, context=None):
        import wasmtime

        paths = ensure_assets(model_dir)
        self._store = wasmtime.Store(wasmtime.Engine())
        linker = wasmtime.Linker(self._store.engine)
        linker.define(
            self._store, 'env', 'now',
            wasmtime.Func(self._store, wasmtime.FuncType([], [wasmtime.ValType.f64()]),
                          lambda: time.monotonic()),
        )
        module = wasmtime.Module.from_file(self._store.engine, str(paths['wasm']))
        inst = linker.instantiate(self._store, module)
        ex = inst.exports(self._store)
        self._ex = ex
        self._wt = wasmtime
        self._closed = False
        self._leftover = np.zeros(0, dtype=np.float32)

        def alloc(n: int) -> int:
            return int(ex['tinyasr_alloc'](self._store, max(1, n)))

        def dealloc(p: int, n: int):
            ex['tinyasr_dealloc'](self._store, p, max(1, n))

        def cstr(p: int, limit: int = 16384) -> str:
            if not p:
                return ''
            raw = ex['memory'].read(self._store, p, min(p + limit, 1 << 30))
            return raw.split(b'\0', 1)[0].decode('utf-8', 'replace')

        self._alloc, self._dealloc, self._cstr = alloc, dealloc, cstr
        self._err = alloc(512)

        asr_data = paths['asr'].read_bytes()
        vad_data = paths['vad'].read_bytes()
        pa, pv = alloc(len(asr_data)), alloc(len(vad_data))
        try:
            ex['memory'].write(self._store, asr_data, pa)
            ex['memory'].write(self._store, vad_data, pv)
            self._models = int(ex['tinyasr_load'](
                self._store, pa, len(asr_data), pv, len(vad_data), self._err, 512))
        finally:
            dealloc(pa, len(asr_data))
            dealloc(pv, len(vad_data))
        if not self._models:
            raise RuntimeError('tinyasr_load 失败: ' + cstr(self._err))

        self.chunk_ms = int(ex['tinyasr_chunk_ms'](self._store, self._models)) or 640

        lang_bytes = lang.encode('utf-8') + b'\0'
        pl = alloc(len(lang_bytes))
        try:
            ex['memory'].write(self._store, lang_bytes, pl)
            # clock 传 0（NULL）：库按 decode_rtf 估计重解码间隔
            self._session = int(ex['tinyasr_session_new'](
                self._store, self._models, pl, 0,
                int(beam), int(bool(low_cpu)), self._err, 512))
        finally:
            dealloc(pl, len(lang_bytes))
        if not self._session:
            ex['tinyasr_free'](self._store, self._models)
            raise RuntimeError('tinyasr_session_new 失败: ' + cstr(self._err))
        if context:
            self.set_context(**context)

    def set_context(self, title=None, description=None, caption=None, score=1.5):
        """热词偏置（替代 initial_prompt），作用于全上下文重解码。"""
        ptrs = []
        for s in (title, description, caption):
            if s:
                b = s.encode('utf-8') + b'\0'
                p = self._alloc(len(b))
                self._ex['memory'].write(self._store, b, p)
                ptrs.append((p, len(b)))
            else:
                ptrs.append((0, 0))
        try:
            self._ex['tinyasr_session_set_context'](
                self._store, self._session, ptrs[0][0], ptrs[1][0], ptrs[2][0], float(score))
        finally:
            for p, n in ptrs:
                if p:
                    self._dealloc(p, n)

    def _push_one(self, pcm: np.ndarray) -> list[dict]:
        n = pcm.size
        p = self._alloc(n * 4)
        try:
            self._ex['memory'].write(self._store, pcm.tobytes(), p)
            ret = int(self._ex['tinyasr_session_push'](self._store, self._session, p, n))
            return json.loads(self._cstr(ret) or '[]')
        finally:
            self._dealloc(p, n * 4)

    def push(self, pcm: np.ndarray) -> list[dict]:
        return self._feed(pcm, self._push_one)

    def finish(self) -> list[dict]:
        events: list[dict] = []
        if self._leftover.size:
            events.extend(self._push_one(self._leftover))
            self._leftover = np.zeros(0, dtype=np.float32)
        ret = int(self._ex['tinyasr_session_finish'](self._store, self._session))
        events.extend(json.loads(self._cstr(ret) or '[]'))
        return events

    def close(self):
        if self._closed:
            return
        self._closed = True
        ex, s = self._ex, self._store
        ex['tinyasr_session_free'](s, self._session)
        ex['tinyasr_free'](s, self._models)
        self._dealloc(self._err, 512)


class TinyAsrNative(_ChunkFeeder):
    """通过 ctypes 调用 tinyasr C API 动态库（tinyasr.dll / libtinyasr.so）。"""

    def __init__(self, dll_path: str, model_dir='models', lang='zh', beam=1,
                 low_cpu=True, threads=0, context=None):
        paths = ensure_assets(model_dir)
        lib = ctypes.CDLL(dll_path)
        c_int, c_uint, c_void_p, c_char_p, c_size_t, c_float = (
            ctypes.c_int, ctypes.c_uint, ctypes.c_void_p, ctypes.c_char_p,
            ctypes.c_size_t, ctypes.c_float)

        lib.tinyasr_load_file.argtypes = [c_char_p, c_char_p, c_char_p, c_size_t]
        lib.tinyasr_load_file.restype = c_void_p
        lib.tinyasr_set_threads.argtypes = [c_void_p, c_uint]
        lib.tinyasr_chunk_ms.argtypes = [c_void_p]
        lib.tinyasr_chunk_ms.restype = c_uint
        lib.tinyasr_session_new.argtypes = [c_void_p, c_char_p, c_void_p, c_uint, c_int, c_char_p, c_size_t]
        lib.tinyasr_session_new.restype = c_void_p
        lib.tinyasr_session_push.argtypes = [c_void_p, ctypes.POINTER(c_float), c_size_t]
        lib.tinyasr_session_push.restype = c_char_p
        lib.tinyasr_session_finish.argtypes = [c_void_p]
        lib.tinyasr_session_finish.restype = c_char_p
        lib.tinyasr_session_set_context.argtypes = [c_void_p, c_char_p, c_char_p, c_char_p, c_float]
        lib.tinyasr_session_free.argtypes = [c_void_p]
        lib.tinyasr_free.argtypes = [c_void_p]

        err = ctypes.create_string_buffer(512)
        self._lib = lib
        self._err = err
        self._closed = False
        self._leftover = np.zeros(0, dtype=np.float32)

        self._models = lib.tinyasr_load_file(
            str(paths['asr']).encode('utf-8'), str(paths['vad']).encode('utf-8'), err, 512)
        if not self._models:
            raise RuntimeError('tinyasr_load_file 失败: ' + err.value.decode('utf-8', 'replace'))
        if threads > 1:
            lib.tinyasr_set_threads(self._models, int(threads))
        self.chunk_ms = int(lib.tinyasr_chunk_ms(self._models)) or 640

        self._session = lib.tinyasr_session_new(
            self._models, lang.encode('utf-8'), None, int(beam), int(bool(low_cpu)), err, 512)
        if not self._session:
            lib.tinyasr_free(self._models)
            raise RuntimeError('tinyasr_session_new 失败: ' + err.value.decode('utf-8', 'replace'))
        if context:
            self.set_context(**context)

    def set_context(self, title=None, description=None, caption=None, score=1.5):
        enc = lambda s: s.encode('utf-8') if s else None
        self._lib.tinyasr_session_set_context(
            self._session, enc(title), enc(description), enc(caption), float(score))

    def _push_one(self, pcm: np.ndarray) -> list[dict]:
        buf = np.ascontiguousarray(pcm, dtype=np.float32)
        ptr = buf.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
        return json.loads(self._lib.tinyasr_session_push(self._session, ptr, buf.size) or '[]')

    def push(self, pcm: np.ndarray) -> list[dict]:
        return self._feed(pcm, self._push_one)

    def finish(self) -> list[dict]:
        events: list[dict] = []
        if self._leftover.size:
            events.extend(self._push_one(self._leftover))
            self._leftover = np.zeros(0, dtype=np.float32)
        events.extend(json.loads(self._lib.tinyasr_session_finish(self._session) or '[]'))
        return events

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._lib.tinyasr_session_free(self._session)
        self._lib.tinyasr_free(self._models)


def TinyAsrEngine(model_dir='models', lang='zh', beam=1, low_cpu=True,
                  threads=0, context=None, dll_path=None):
    """工厂：优先原生 DLL，否则使用官方 WASM。"""
    dll = dll_path or os.environ.get('TINYASR_DLL')
    if not dll:
        candidate = pathlib.Path(model_dir) / ('tinyasr.dll' if os.name == 'nt' else 'libtinyasr.so')
        if candidate.exists():
            dll = str(candidate)
    if dll:
        print(f'[tinyasr] 使用原生库: {dll}', flush=True)
        return TinyAsrNative(dll, model_dir, lang, beam, low_cpu, threads, context)
    print('[tinyasr] 使用官方 WASM 流式后端（wasmtime）', flush=True)
    return TinyAsrWasm(model_dir, lang, beam, low_cpu, threads, context)
