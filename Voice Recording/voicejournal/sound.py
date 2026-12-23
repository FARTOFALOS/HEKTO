"""Звук до фраз: приведение к 16 кГц, лента того, что играет ноутбук, и вычитание её из микрофона."""
import math
import threading

import numpy as np

from .clock import SampleClock
from .config import RATE

FRAME = RATE // 100                # 10 мс: с такими кусками работает эхоподавление
SILENT_DB = -65.0                  # тише этого ноутбук считается молчащим


def dbfs(x):
    """Громкость куска в децибелах относительно предела. Тишина — минус 120, а не минус бесконечность."""
    if len(x) == 0:
        return -120.0
    p = float(np.mean(np.square(x, dtype=np.float64)))
    return 10 * math.log10(p) if p > 1e-12 else -120.0


def to_int16(x):
    return np.clip(np.rint(x * 32767.0), -32768, 32767).astype(np.int16)


class Resampler:
    """Поток с частотой src -> 16 кГц. Полифазный фильтр без сдвига: выход k стоит ровно на входе k * src / 16000."""

    def __init__(self, src, dst=RATE, half=24):
        g = math.gcd(src, dst)
        self.src, self.up, self.down = src, dst // g, src // g
        ratio = max(1.0, self.down / self.up)
        self.taps = 2 * int(math.ceil(half * ratio))
        cut = 0.94 / ratio                                    # доля от половины частоты входа
        self.offs = np.arange(self.taps) - self.taps // 2 + 1
        bank = np.empty((self.up, self.taps), np.float32)
        for p in range(self.up):
            t = self.offs - p / self.up
            h = cut * np.sinc(cut * t) * np.i0(8.0 * np.sqrt(np.clip(1 - (2 * t / self.taps) ** 2, 0, None))) / np.i0(8.0)
            bank[p] = h / h.sum()
        self.bank = bank
        self.same = self.up == self.down
        self.reset()

    def reset(self):
        self.base = -(self.taps // 2 - 1)
        self.buf = np.zeros(-self.base, np.float32)
        self.k = 0

    def __call__(self, x):
        x = np.asarray(x, np.float32)
        if self.same:
            self.k += len(x)
            return x
        self.buf = np.concatenate((self.buf, x))
        last = self.base + len(self.buf) - 1 - self.taps // 2
        end = ((last + 1) * self.up - 1) // self.down + 1     # сколько выходов уже можно посчитать
        if end <= self.k:
            return np.empty(0, np.float32)
        pos = np.arange(self.k, end, dtype=np.int64) * self.down
        at, phase = pos // self.up, pos % self.up
        y = np.einsum("ij,ij->i", self.buf[at[:, None] + self.offs[None, :] - self.base], self.bank[phase])
        self.k = end
        keep = (self.k * self.down) // self.up + int(self.offs[0])
        if keep > self.base:
            self.buf, self.base = self.buf[keep - self.base:], keep
        return y.astype(np.float32)


class LaptopSound:
    """Что ноутбук играл и когда. Сдвиг между микрофоном и колонками держится постоянным: если он прыгает хотя бы на пару
    миллисекунд, подавитель эха разучивается и пропускает начало следующей фразы ноутбука."""

    KEEP = 5 * RATE
    SILENCE_NS = 200_000_000                                  # столько без кусков — лента начинается заново
    SLACK, JUMP = RATE // 1000, RATE // 50                    # до 1 мс не трогаем, до 20 мс подтягиваем плавно

    def __init__(self, src_rate, latency_s=0.0):
        self.src, self.latency, self.rs, self.lock = src_rate, latency_s, Resampler(src_rate), threading.Lock()
        self.clock, self.total, self.last_ns = None, 0, 0
        self.buf, self.first, self.next = np.empty(0, np.float32), 0, None

    def push(self, mono, arrived_ns):
        """mono — кусок с частотой устройства, arrived_ns — когда он пришёл."""
        with self.lock:
            if self.clock is None or arrived_ns - self.last_ns > self.SILENCE_NS:
                self.clock, self.total, self.next = SampleClock(self.src, self.latency), 0, None
                self.rs.reset()
                self.buf, self.first = np.empty(0, np.float32), 0
            self.last_ns = arrived_ns
            self.total += len(mono)
            if self.clock.push(self.total, arrived_ns):
                self.clock = None                             # звук терялся: лента начнётся заново
                return
            self.buf = np.concatenate((self.buf, self.rs(mono)))[-self.KEEP:]
            self.first = self.rs.k - len(self.buf)

    def read(self, start_ns, n):
        """n отсчётов с момента start_ns. Чего не играло, то нули."""
        out = np.zeros(n, np.float32)
        with self.lock:
            if self.clock is None:
                return out
            want = int(round((start_ns - self.clock.base) * RATE / 1_000_000_000))
            at = want if self.next is None else self.next
            off = want - at
            if abs(off) > self.JUMP:
                at = want
            elif abs(off) > self.SLACK:
                at += 1 if off > 0 else -1
            self.next = at + n
            a, b = max(at, self.first), min(at + n, self.first + len(self.buf))
            if a < b:
                out[a - at:b - at] = self.buf[a - self.first:b - self.first]
        return out


class EchoCanceller:
    """Эхоподавление WebRTC. Громкость не выравнивается и шум не давится: и то и другое стёрло бы то, как сказано."""

    def __init__(self, delay_ms=20):
        from livekit import rtc
        self._frame = rtc.AudioFrame
        self.apm = rtc.AudioProcessingModule(echo_cancellation=True, high_pass_filter=True)
        self.apm.set_stream_delay_ms(delay_ms)

    def _wrap(self, x):
        return self._frame(data=bytearray(to_int16(x).tobytes()), sample_rate=RATE, num_channels=1, samples_per_channel=FRAME)

    def __call__(self, mic, laptop):
        """Кусок 10 мс микрофона и то, что в это время играло. Возвращает микрофон без звука ноутбука."""
        self.apm.process_reverse_stream(self._wrap(laptop))
        f = self._wrap(mic)
        self.apm.process_stream(f)
        return np.frombuffer(f.data, np.int16).astype(np.float32) / 32768.0
