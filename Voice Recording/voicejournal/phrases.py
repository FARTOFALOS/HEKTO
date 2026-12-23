"""Речь или тишина и где кончается фраза."""
from collections import deque
from dataclasses import dataclass, field

import numpy as np

from .config import RATE
from .sound import dbfs

HOP = 512                          # 32 мс: шаг модели речи
HOP_MS = HOP * 1000 / RATE

START, KEEP = 0.5, 0.35            # речь началась; речь ещё идёт
PAUSE_MS = 700                     # пауза, после которой фраза закончена
LEAD_MS, TAIL_MS = 250, 250        # сколько тишины оставить вокруг, чтобы не срезать согласные
MIN_SPEECH_MS = 150                # короче — щелчок, а не слово
MAX_MS = 25_000                    # длиннее модель текста не берёт за раз
LOOK_BACK_MS = 6_000               # где искать самое тихое место, если говорит без пауз


class SpeechModel:
    """Silero: вероятность речи на каждые 32 мс."""

    CONTEXT = 64

    def __init__(self, path):
        import onnxruntime as ort
        o = ort.SessionOptions()
        o.intra_op_num_threads = o.inter_op_num_threads = 1
        self.net = ort.InferenceSession(str(path), o, providers=["CPUExecutionProvider"])
        names = {i.name for i in self.net.get_inputs()}
        if not {"input", "state", "sr"} <= names:
            raise RuntimeError(f"у модели речи другие входы: {sorted(names)}")
        self.sr = np.array(RATE, np.int64)
        self.reset()

    def reset(self):
        self.state = np.zeros((2, 1, 128), np.float32)
        self.tail = np.zeros(self.CONTEXT, np.float32)

    def __call__(self, x):
        x = np.asarray(x, np.float32)
        p, self.state = self.net.run(None, {"input": np.concatenate((self.tail, x))[None], "state": self.state, "sr": self.sr})
        self.tail = x[-self.CONTEXT:]
        return float(p.reshape(-1)[0])


@dataclass
class Phrase:
    first: int                     # номер отсчёта 16 кГц, где началась речь
    last: int                      # где кончилась
    lead: int                      # сколько отсчётов тишины перед речью осталось в звуке
    audio: np.ndarray
    speech_ms: int
    vad: float
    noise_db: float
    cut: str
    extra: list = field(default_factory=list)


class Cutter:
    """Подаёшь куски по 32 мс с вероятностью речи, получаешь законченные фразы."""

    def __init__(self):
        self.pos = 0                                           # номер отсчёта начала следующего куска
        self.before = deque(maxlen=int(np.ceil(LEAD_MS / HOP_MS)))
        self.noise = deque(maxlen=int(10_000 / HOP_MS))        # громкость тишины за последние секунды
        self._clear()

    def _clear(self):
        self.on, self.hops, self.probs, self.extra, self.start, self.quiet = False, [], [], [], 0, 0

    def feed(self, x, p, extra=None):
        """extra — что приложить к куску (например, играл ли ноутбук). Возвращает фразу или None."""
        at, self.pos = self.pos, self.pos + HOP
        if not self.on:
            if p >= START:
                lead = list(self.before)
                self.on, self.start, self.quiet = True, at, 0
                self.lead = len(lead)
                self.hops, self.probs, self.extra = [h for h, _ in lead] + [x], [0.0] * len(lead) + [p], [e for _, e in lead] + [extra]
                self.before.clear()
                return None
            self.noise.append(dbfs(x))
            self.before.append((x, extra))
            return None
        self.hops.append(x)
        self.probs.append(p)
        self.extra.append(extra)
        self.quiet = 0 if p >= KEEP else self.quiet + 1
        if self.quiet * HOP_MS >= PAUSE_MS:
            return self._close("pause")
        if len(self.hops) * HOP_MS >= MAX_MS:
            return self._split()
        return None

    def flush(self, cut):
        """Запись остановлена посреди слова: что успело прозвучать, сохраняется."""
        out = self._close(cut) if self.on else None
        self.before.clear()
        return out

    def skip(self, samples):
        """Звук пропал: счётчик идёт дальше, чтобы время следующих фраз осталось верным."""
        self.pos += samples

    def _phrase(self, n_hops, tail_hops, cut):
        """Фраза из первых n_hops кусков речи и tail_hops кусков тишины после неё."""
        probs = np.array(self.probs[:n_hops])
        said = probs >= KEEP
        speech = int(round(said.sum() * HOP_MS))
        if speech < MIN_SPEECH_MS:
            return None
        lastp = int(np.flatnonzero(said)[-1])
        keep = min(n_hops + tail_hops, lastp + 1 + int(np.ceil(TAIL_MS / HOP_MS)))
        return Phrase(first=self.start, last=self.start + (lastp + 1 - self.lead) * HOP, lead=self.lead * HOP,
                      audio=np.concatenate(self.hops[:keep]), speech_ms=speech, vad=float(probs[said].mean()),
                      noise_db=float(np.median(self.noise)) if self.noise else -120.0, cut=cut, extra=self.extra[:keep])

    def _close(self, cut):
        n = len(self.hops) - self.quiet
        out = self._phrase(n, self.quiet, cut)
        tail = [(h, e) for h, e in zip(self.hops[n:], self.extra[n:])]
        self._clear()
        self.before.extend(tail[-self.before.maxlen:])
        return out

    def _split(self):
        """Говорит без пауз дольше предела: режем по самому тихому месту и продолжаем без потерь."""
        back = int(LOOK_BACK_MS / HOP_MS)
        tail = np.array(self.probs[-back:]) + 1e-3 * np.array([dbfs(h) for h in self.hops[-back:]])
        at = len(self.hops) - back + int(np.argmin(tail)) + 1
        out = self._phrase(at, 0, "length")
        self.start += (at - self.lead) * HOP
        self.lead = 0
        self.hops, self.probs, self.extra = self.hops[at:], self.probs[at:], self.extra[at:]
        self.quiet = min(self.quiet, len(self.hops))
        return out
