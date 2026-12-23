"""Проверки идут на временной папке: настоящие записи владельца они не видят и не трогают."""
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from voicejournal import config, store  # noqa: E402

MODELS = config.MODELS                      # модели настоящие, данные временные


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA", tmp_path)
    monkeypatch.setattr(config, "DB", tmp_path / "journal.sqlite3")
    monkeypatch.setattr(config, "LOGS", tmp_path / "logs")
    for name in ("LIVE", "TRADES", "USAGE"):
        monkeypatch.setattr(config, name, tmp_path / "нет" / name)
    store.init()
    return tmp_path


class FakeDevice:
    """Микрофон и колонки из массивов. Куски приходят с опозданием, как у настоящего устройства."""

    name, no_laptop = "проверка", None

    def __init__(self, mic, laptop=None, rate=48000, start_ns=10_000_000_000, latency=0.01, jitter_ms=15, seed=1, lose=None, quiet_blocks=True):
        from voicejournal.sound import LaptopSound
        self.mic, self.rate, self.latency, self.start = mic.astype(np.float32), rate, latency, start_ns
        self.sound = None if laptop is None else laptop.astype(np.float32)
        self.laptop = None if laptop is None else LaptopSound(rate, latency)
        self.rng, self.jitter, self.i, self.j, self.n = np.random.default_rng(seed), jitter_ms * 1e6, 0, 0, rate // 50
        self.lose = lose                    # (с, по) в секундах: звук, который устройство потеряло
        self.quiet_blocks = quiet_blocks    # приходят ли куски, пока колонки молчат

    def _arrives(self, end):
        return int(self.start + end / self.rate * 1e9 + self.latency * 1e9 + self.rng.exponential(self.jitter / 5))

    def read(self, timeout=0.5):
        if self.i >= len(self.mic):
            return None
        a, self.i = self.i, self.i + self.n
        if self.lose and self.lose[0] * self.rate <= a < self.lose[1] * self.rate:
            return self.read(timeout)
        while self.laptop is not None and self.j < min(len(self.sound), self.i + self.n):
            b, self.j = self.j, self.j + self.n
            block = self.sound[b:self.j]
            if self.quiet_blocks or np.any(block):
                self.laptop.push(block, self._arrives(b + len(block)))
        return self.mic[a:self.i], self._arrives(self.i)

    def changed(self):
        return False

    def close(self):
        pass


@pytest.fixture
def fake():
    return FakeDevice


@pytest.fixture(scope="session")
def speech_model():
    from voicejournal.phrases import SpeechModel
    path = MODELS / "silero-vad" / "silero_vad.onnx"
    if not path.exists():
        pytest.skip("модель речи не скачана")
    return SpeechModel(path)
