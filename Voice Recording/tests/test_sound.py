"""Время, приведение частоты, нарезка на фразы. Без микрофона и без моделей."""
import numpy as np
import pytest

from voicejournal.clock import SampleClock
from voicejournal.config import RATE
from voicejournal.phrases import HOP, HOP_MS, Cutter
from voicejournal.sound import LaptopSound, Resampler, dbfs


@pytest.mark.parametrize("src", [48000, 44100, 96000, 16000])
def test_resampler_keeps_time_and_level(src):
    """Тон остаётся на своём месте и своей громкости, как бы ни были нарезаны куски."""
    t = np.arange(src * 2) / src
    x = 0.5 * np.sin(2 * np.pi * 440 * t)
    rs, rng, out, i = Resampler(src), np.random.default_rng(0), [], 0
    while i < len(x):
        n = int(rng.integers(1, 2000))
        out.append(rs(x[i:i + n]))
        i += n
    y = np.concatenate(out)
    want = 0.5 * np.sin(2 * np.pi * 440 * np.arange(len(y)) / RATE)
    assert len(y) > RATE * 2 - 200
    assert np.max(np.abs(y[200:] - want[200:])) < 0.005


def test_resampler_removes_what_16k_cannot_hold():
    x = np.sin(2 * np.pi * 12000 * np.arange(48000) / 48000)
    assert dbfs(Resampler(48000)(x)[500:]) < -60


def test_clock_ignores_late_blocks():
    """Опоздания прихода не сдвигают время звука."""
    rng, c, rate = np.random.default_rng(3), SampleClock(48000, 0.01), 48000
    for k in range(1, 3000):
        total = k * 960
        c.push(total, int(5e9 + total / rate * 1e9 + 0.01 * 1e9 + rng.exponential(8e6)))
    assert abs(c.mono(1_000_000) - (5e9 + 1_000_000 / rate * 1e9)) < 1e6      # точнее миллисекунды


def test_clock_follows_drift():
    """Звуковая карта спешит на 0,01%: за час это 0,36 с, а ошибка времени остаётся в пределах нескольких миллисекунд."""
    c, rate, real = SampleClock(48000), 48000, 48000 * 1.0001
    for k in range(1, 180_000):
        total = k * 960
        c.push(total, int(total / real * 1e9))
    assert abs(c.mono(total) - total / real * 1e9) < 5e6


def test_clock_reports_lost_sound():
    c, lost = SampleClock(48000), []
    for k in range(1, 400):
        hole = 0.5e9 if k > 100 else 0
        r = c.push(k * 960, int(k * 0.02e9 + hole))
        if r:
            lost.append(r)
    assert lost == [pytest.approx(500, abs=1)]
    assert abs(c.mono(399 * 960) - (399 * 0.02e9 + 0.5e9)) < 1e6


def test_laptop_ribbon_puts_sound_where_it_played():
    """Звук ложится на своё время и до молчания колонок, и после него. Там, где не играло, — нули."""
    r = LaptopSound(48000)
    tone = 0.3 * np.sin(2 * np.pi * 500 * np.arange(960) / 48000)
    for start in (1e9, 3e9):
        for k in range(50):
            r.push(tone, int(start + (k + 1) * 0.02e9))
        assert dbfs(r.read(int(start + 0.5e9), 1600)) > -20
        assert not np.any(r.read(int(start + 1.5e9), 1600))


def test_laptop_ribbon_does_not_jump():
    """Куски приходят неровно, а лента читается подряд, без пропущенных и повторённых отсчётов."""
    r, rng, got = LaptopSound(16000), np.random.default_rng(2), []
    x = np.arange(16000 * 6, dtype=np.float32)
    for k in range(300):
        r.push(x[k * 320:(k + 1) * 320], int(1e9 + (k + 1) * 0.02e9 + rng.exponential(3e6)))
        if k > 60:
            got.append(r.read(int(1e9 + (k - 20) * 0.02e9), 320))
    step = np.diff(np.concatenate(got)[16000:])
    assert np.mean(step == 1) > 0.999


def run(cutter, probs, x=None):
    out = []
    for i, p in enumerate(probs):
        hop = np.full(HOP, 0.1 if p > 0.4 else 0.001, np.float32) if x is None else x[i]
        got = cutter.feed(hop, p)
        if got:
            out.append(got)
    return out


def test_phrase_bounds_are_speech_not_padding():
    q, s = [0.0] * 40, [0.9] * 30
    a, b = run(Cutter(), q + s + q + s + q)
    assert (a.first, a.last) == (40 * HOP, 70 * HOP)
    assert (b.first, b.last) == (110 * HOP, 140 * HOP)
    assert a.cut == "pause" and a.lead == 8 * HOP
    assert len(a.audio) == a.lead + 30 * HOP + 8 * HOP


def test_short_pause_does_not_break_a_phrase():
    assert len(run(Cutter(), [0.0] * 20 + [0.9] * 20 + [0.1] * 15 + [0.9] * 20 + [0.0] * 40)) == 1


def test_click_is_not_a_word():
    assert run(Cutter(), [0.0] * 20 + [0.9] * 3 + [0.0] * 40) == []


def test_long_speech_is_split_without_loss():
    """Минута без пауз режется на куски подряд: ни один отсчёт не пропал и не повторился."""
    n = int(60_000 / HOP_MS)
    x = [np.full(HOP, 0.1, np.float32) + i * 1e-5 for i in range(n)]
    c = Cutter()
    parts = run(c, [0.9] * n, x) + [c.flush("button")]
    assert len(parts) >= 3 and all(len(p.audio) <= 25.1 * RATE for p in parts)
    assert parts[0].first == 0 and all(a.last == b.first for a, b in zip(parts, parts[1:]))
    assert np.array_equal(np.concatenate([p.audio for p in parts]), np.concatenate(x))


def test_button_keeps_the_unfinished_phrase():
    c = Cutter()
    assert run(c, [0.0] * 20 + [0.9] * 20) == []
    p = c.flush("button")
    assert p.cut == "button" and p.last - p.first == 20 * HOP
    assert c.flush("button") is None
