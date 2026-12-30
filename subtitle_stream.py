"""
tinyasr 事件 → 字幕事件适配层

把 tinyasr 的 commit / partial / eou 事件转换成现有字幕流程的
partial（临时字幕）与 final（定稿字幕），并负责长句强制定稿与去重节流。
"""

from __future__ import annotations

import time

import numpy as np


def _words_text(words) -> str:
    # 中文词带 join=true，按字拼接，不加空格
    return ''.join(w.get('text', '') for w in words)


class SubtitleSession:
    def __init__(self, engine, on_partial, on_final,
                 eou_threshold=0.5, max_utterance=12.0, partial_interval=0.12):
        self.engine = engine
        self.on_partial = on_partial
        self.on_final = on_final
        self.eou_threshold = eou_threshold
        self.max_utterance = max_utterance
        self.partial_interval = partial_interval
        self.commit_text = ''
        self.pending_text = ''
        self._last_partial = ''
        self._last_emit = 0.0
        self._sentence_start = time.monotonic()

    def _finalize(self, now: float):
        text = (self.pending_text or self.commit_text).strip()
        if text:
            self.on_final(text)
        self.commit_text = ''
        self.pending_text = ''
        self._last_partial = ''
        self._last_emit = now
        self._sentence_start = now

    def _handle(self, events, now: float):
        changed = False
        for ev in events:
            kind = ev.get('type')
            if kind == 'commit':
                self.commit_text += _words_text(ev.get('words', ()))
                self.pending_text = self.commit_text
                changed = True
            elif kind == 'partial':
                self.pending_text = self.commit_text + _words_text(
                    list(ev.get('open', ())) + list(ev.get('tail', ())))
                changed = True
            elif kind == 'eou':
                if float(ev.get('p', 0.0)) > self.eou_threshold:
                    self._finalize(now)
                    changed = False
        if changed and self.pending_text.strip():
            text = self.pending_text.strip()
            if text != self._last_partial and (now - self._last_emit) >= self.partial_interval:
                self.on_partial(text)
                self._last_partial = text
                self._last_emit = now

    def push(self, pcm: np.ndarray):
        now = time.monotonic()
        self._handle(self.engine.push(pcm), now)
        self.tick(now)

    def tick(self, now: float | None = None):
        """静音期间也检查长句强制定稿。"""
        now = now if now is not None else time.monotonic()
        if self.pending_text and (now - self._sentence_start) >= self.max_utterance:
            self._finalize(now)

    def finish(self):
        now = time.monotonic()
        self._handle(self.engine.finish(), now)
        if self.pending_text or self.commit_text:
            self._finalize(now)
