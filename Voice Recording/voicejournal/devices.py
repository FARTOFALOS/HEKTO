"""Микрофон и звук колонок через Windows. Одно открытое устройство — один объект Device."""
import ctypes
import queue
import time

import numpy as np

from .sound import LaptopSound


class NoSound(Exception):
    """Микрофон не открылся или перестал присылать звук. Текст показывается владельцу."""


class _Guid(ctypes.Structure):
    _fields_ = [("a", ctypes.c_uint32), ("b", ctypes.c_uint16), ("c", ctypes.c_uint16), ("d", ctypes.c_ubyte * 8)]

    def __init__(self, text):
        super().__init__()
        ctypes.WinDLL("ole32").CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(self))


def default_ids():
    """Какие устройства Windows сейчас считает основными: (микрофон, колонки). По смене видно, что подключили наушники."""
    ole = ctypes.WinDLL("ole32")
    ole.CoInitializeEx(None, 0)
    enum = ctypes.c_void_p()
    if ole.CoCreateInstance(ctypes.byref(_Guid("{BCDE0395-E52F-467C-8E3D-C4579291692E}")), None, 1,
                            ctypes.byref(_Guid("{A95664D2-9614-4F35-A746-DE8DB63617E6}")), ctypes.byref(enum)):
        return None, None

    def call(obj, slot, types, *args):
        table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *types)(table[slot])(obj, *args)

    ids = []
    for flow in (1, 0):                                       # 1 — микрофон, 0 — колонки
        dev, text = ctypes.c_void_p(), ctypes.c_void_p()
        if call(enum, 4, (ctypes.c_int, ctypes.c_int, ctypes.c_void_p), flow, 0, ctypes.byref(dev)):
            ids.append(None)
            continue
        call(dev, 5, (ctypes.c_void_p,), ctypes.byref(text))
        ids.append(ctypes.wstring_at(text.value) if text.value else None)
        ole.CoTaskMemFree(text)
        call(dev, 2, ())
    call(enum, 2, ())
    return tuple(ids)


def _mono(data, channels):
    x = np.frombuffer(data, np.int16).astype(np.float32) / 32768.0
    return x if channels == 1 else x.reshape(-1, channels)[:, 0]


class Device:
    """Открытый микрофон и лента того, что играет ноутбук."""

    BLOCK_S = 0.02

    def __init__(self):
        import pyaudiowpatch as pa
        self.ids = default_ids()
        self.q, self.streams, self.laptop, self.no_laptop = queue.SimpleQueue(), [], None, None
        self.pa = pa.PyAudio()
        try:
            api = self.pa.get_host_api_info_by_type(pa.paWASAPI)
            if api["defaultInputDevice"] < 0:
                raise NoSound("Windows не видит микрофона")
            info = self.pa.get_device_info_by_index(api["defaultInputDevice"])
            self.name, self.rate = info["name"], int(info["defaultSampleRate"])
            ch = max(1, min(2, int(info["maxInputChannels"])))

            def heard(data, frames, when, status):
                self.q.put((data, ch, time.perf_counter_ns()))
                return None, pa.paContinue

            mic = self.pa.open(format=pa.paInt16, channels=ch, rate=self.rate, input=True, input_device_index=info["index"],
                               frames_per_buffer=int(self.rate * self.BLOCK_S), stream_callback=heard, start=False)
            self.latency = float(mic.get_input_latency())
            self.streams.append(mic)
            self._open_laptop(pa)
            for s in self.streams:
                s.start_stream()
        except NoSound:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise NoSound(f"микрофон не открылся: {exc}") from exc

    def _open_laptop(self, pa):
        """Без звука колонок запись всё равно идёт, но журнал честно помечает, что вычитать нечего."""
        try:
            info = self.pa.get_default_wasapi_loopback()
            rate, ch = int(info["defaultSampleRate"]), int(info["maxInputChannels"])
            box = {}

            def played(data, frames, when, status):
                if "ribbon" in box:
                    box["ribbon"].push(_mono(data, ch), time.perf_counter_ns())
                return None, pa.paContinue

            s = self.pa.open(format=pa.paInt16, channels=ch, rate=rate, input=True, input_device_index=info["index"],
                             frames_per_buffer=int(rate * self.BLOCK_S), stream_callback=played, start=False)
            self.streams.append(s)
            self._play_silence(pa, rate)
            self.laptop = box["ribbon"] = LaptopSound(rate, float(s.get_input_latency()))
        except Exception as exc:
            self.no_laptop = str(exc)

    def _play_silence(self, pa, rate):
        """Пока колонки молчат, Windows не отдаёт их звук, и его время каждый раз пришлось бы угадывать заново. Неслышный
        поток нулей держит ленту непрерывной."""
        info = self.pa.get_device_info_by_index(self.pa.get_host_api_info_by_type(pa.paWASAPI)["defaultOutputDevice"])
        ch = int(info["maxOutputChannels"])
        self.streams.append(self.pa.open(format=pa.paInt16, channels=ch, rate=rate, output=True, output_device_index=info["index"],
                                         frames_per_buffer=int(rate * self.BLOCK_S), start=False,
                                         stream_callback=lambda data, n, when, status: (bytes(2 * ch * n), pa.paContinue)))

    def read(self, timeout=0.5):
        """Следующий кусок микрофона: (отсчёты, когда пришёл). None, если за это время ничего не пришло."""
        try:
            data, ch, at = self.q.get(timeout=timeout)
        except queue.Empty:
            return None
        return _mono(data, ch), at

    def changed(self):
        ids = default_ids()
        return ids != self.ids and ids[0] is not None

    def close(self):
        for s in self.streams:
            try:
                s.close()
            except Exception:
                pass
        self.streams = []
        self.pa.terminate()
