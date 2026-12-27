"""仅在内存中保留本机历史的片段计数。"""

import re
import threading
import time
from core.output_history import list_outputs, history_epoch


class LocalLearner:
    def __init__(self, reader=None, clock=None, epoch=None):
        self._epoch = epoch or (history_epoch if reader is None else lambda: 0)
        self._gen = None
        self._reader = reader or (lambda: list_outputs(limit=500))
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._data, self._busy, self._token = {}, False, None
        self._req = self._last_ok_req = 0
        self._last_ok = None

    def snapshot(self):
        current = self._epoch()
        with self._lock:
            return dict(self._data) if self._gen == current else {}

    def request(self):
        current = self._epoch()
        with self._lock:
            if current != self._gen:
                self._gen = current
                self._data, self._last_ok = {}, None
            if current is None:
                return
            self._req += 1
            if self._busy:
                return
            now = self._clock()
            if (
                self._last_ok is not None
                and now - self._last_ok < 1800
                and self._req - self._last_ok_req < 200
            ):
                return
            self._busy = True
            self._token = token = object()
            gen, stamp = self._gen, self._req
        try:
            threading.Thread(target=self._run, args=(gen, stamp, token), daemon=True).start()
        except Exception:
            with self._lock:
                if self._token is token:
                    self._busy, self._token = False, None

    def _run(self, gen, stamp, token):
        try:
            new = self._compute(self._reader() or [])
            current = self._epoch()
            with self._lock:
                if gen == self._gen == current and self._token is token:
                    self._data, self._last_ok, self._last_ok_req = (
                        new,
                        self._clock(),
                        stamp,
                    )
        except Exception:
            pass
        finally:
            with self._lock:
                if self._token is token:
                    self._busy, self._token = False, None

    @staticmethod
    def _compute(items):
        counts, seen = {}, set()
        bad = set("/\\=;{}[]()<>`\"'“”‘’")
        for item in list(items)[:500]:
            text = item.get("text", "") if isinstance(item, dict) else ""
            if not isinstance(text, str) or not text:
                continue
            for s in re.split(r"[。！？!?；;\n\r]+", text[:512]):
                s = s.strip()
                if not s or s in seen or any(c in bad for c in s):
                    continue
                seen.add(s)
                words = set()
                for run in re.findall(r"[\u4e00-\u9fff]+", s):
                    for n in (2, 3):
                        for i in range(len(run) - n + 1):
                            words.add(run[i : i + n])
                for w in words:
                    counts[w] = counts.get(w, 0) + 1
        out = [(w, c) for w, c in counts.items() if c >= 3]
        out.sort(key=lambda x: (-x[1], x[0]))
        return dict(out[:8000])

    def clear(self):
        with self._lock:
            self._gen = None
            self._data = {}
            self._last_ok = None


learner = LocalLearner()
