"""Время журнала. Правила — ONTOLOGY.md, раздел 5.

Звук приходит кусками, и каждый кусок может опоздать, но не может прийти раньше, чем прозвучал. Поэтому время звука
берётся не по моменту прихода куска, а по нижней границе опозданий за последние полминуты: счётчик отсчётов даёт
ровную шкалу, нижняя граница привязывает её к часам.
"""
import ctypes
import socket
import struct
import sys
import time
from collections import deque

WINDOW_NS = 30_000_000_000         # окно, в котором ищется самый ранний приход
LATE_NS = 80_000_000               # постоянное опоздание больше этого — потерянный звук, а не задержка
LATE_FOR_NS = 1_000_000_000
STEP_MS = 50                       # скачок часов Windows, который записывается как событие


def now_ms():
    return time.time_ns() // 1_000_000


def wall_offset_ns():
    """Часы минус ровный счётчик. Из трёх замеров берётся самый плотный."""
    best = None
    for _ in range(3):
        a = time.perf_counter_ns()
        w = time.time_ns()
        b = time.perf_counter_ns()
        if best is None or b - a < best[0]:
            best = (b - a, w - (a + b) // 2)
    return best[1]


class WallClock:
    """Перевод ровного счётчика в UTC. Замечает, когда Windows подвинула часы."""

    def __init__(self):
        self.offset = wall_offset_ns()

    def check(self):
        """Обновляет привязку. Возвращает скачок в миллисекундах или None."""
        new = wall_offset_ns()
        jump = (new - self.offset) / 1e6
        self.offset = new
        return jump if abs(jump) >= STEP_MS else None

    def ms(self, mono_ns):
        return int(round((mono_ns + self.offset) / 1e6))


class SampleClock:
    """Номер отсчёта устройства -> ровный счётчик времени."""

    def __init__(self, rate, latency_s=0.0):
        self.rate, self.latency = rate, int(latency_s * 1e9)
        self.window = deque()              # (когда пришёл, привязка), привязки возрастают
        self.late = None                   # (с какого момента опаздывает, наименьшая привязка с тех пор)

    @property
    def base(self):
        return self.window[0][1] if self.window else None

    def push(self, total, mono_ns):
        """total — сколько отсчётов пришло всего, вместе с этим куском. Возвращает потерянные миллисекунды или None."""
        b = mono_ns - self.latency - int(total * 1_000_000_000 / self.rate)
        lost = None
        if self.window and b - self.base > LATE_NS:
            since, low = self.late or (mono_ns, b)
            self.late = (since, min(low, b))
            if mono_ns - since >= LATE_FOR_NS:
                lost = (self.late[1] - self.base) / 1e6
                self.window.clear()
                b, self.late = self.late[1], None
        else:
            self.late = None
        while self.window and self.window[-1][1] >= b:
            self.window.pop()
        self.window.append((mono_ns, b))
        while mono_ns - self.window[0][0] > WINDOW_NS and len(self.window) > 1:
            self.window.popleft()
        return lost

    def mono(self, index):
        return self.base + int(index * 1_000_000_000 / self.rate)


def slept_ns():
    """Сколько всего ноутбук проспал с загрузки: разница двух счётчиков Windows. По росту видно, что был сон."""
    if sys.platform != "win32":
        return 0
    k = ctypes.WinDLL("kernelbase")
    biased, unbiased = ctypes.c_ulonglong(), ctypes.c_ulonglong()
    k.QueryInterruptTime(ctypes.byref(biased))
    k.QueryUnbiasedInterruptTime(ctypes.byref(unbiased))
    return (biased.value - unbiased.value) * 100


NTP = ("time.windows.com", "time.google.com", "pool.ntp.org")


def ntp_offset_ms(servers=NTP, timeout=1.5):
    """Точное время минус часы ноутбука, мс. Часы только измеряются. None, если сервер не ответил."""
    for host in servers:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(timeout)
                t0 = time.time()
                s.sendto(b"\x23" + 47 * b"\0", (host, 123))
                data, _ = s.recvfrom(512)
                t3 = time.time()
            if len(data) < 48:
                continue
            sec = struct.unpack("!12I", data[:48])
            t1, t2 = (sec[i] - 2208988800 + sec[i + 1] / 2 ** 32 for i in (8, 10))
            if t2 <= 0:
                continue
            return ((t1 - t0) + (t2 - t3)) / 2 * 1000, (t3 - t0) * 1000, host
        except OSError:
            continue
    return None
