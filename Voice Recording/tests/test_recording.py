"""Запись целиком: искусственный микрофон, настоящая модель речи, настоящее вычитание звука ноутбука.

Речь для проверки синтезируется Windows прямо в файл, вслух ничего не играет.
"""
import subprocess
import sys
import time

import numpy as np
import pytest

from voicejournal import config, store
from voicejournal.recorder import Pipeline, Recorder
from voicejournal.sound import EchoCanceller, dbfs

SR = 48000
LINES = ["Зачем я опять сюда зашёл, цена стоит у нижнего края.", "Жду подтверждения, пока ничего не делаю.",
         "Закрыл лонг по стопу, минус двенадцать пунктов.", "Спокойно. Сейчас перерыв десять минут."]
LAPTOP = "Volatility strong. The market is moving fast. Price is above the opening range. This is a long notification."


@pytest.fixture(scope="session")
def voices(tmp_path_factory):
    """[(голос владельца), ...], голос ноутбука — массивы 48 кГц без тишины по краям."""
    import soundfile as sf
    if sys.platform != "win32":
        pytest.skip("нужен синтезатор Windows")
    d = tmp_path_factory.mktemp("tts")
    jobs = [(t, "ru", f"o{i}") for i, t in enumerate(LINES)] + [(LAPTOP, "en", "laptop")]
    ps = ["Add-Type -AssemblyName System.Speech",
          "$f = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(48000, 'Sixteen', 'Mono')"]
    for text, lang, name in jobs:
        ps.append(f"$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                  f"$v = $s.GetInstalledVoices() | Where-Object {{ $_.VoiceInfo.Culture.TwoLetterISOLanguageName -eq '{lang}' }} | Select-Object -First 1; "
                  f"$s.SelectVoice($v.VoiceInfo.Name); $s.SetOutputToWaveFile('{d / name}.wav', $f); $s.Speak('{text}'); $s.Dispose()")
    script = d / "say.ps1"
    script.write_text("\n".join(ps), encoding="utf-8-sig")
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)], capture_output=True)
    if r.returncode or not (d / "laptop.wav").exists():
        pytest.skip("нет русского голоса Windows")

    def load(name):
        x = sf.read(str(d / f"{name}.wav"), dtype="float32")[0]
        on = np.flatnonzero(np.abs(x) > 0.01)
        return x[on[0]:on[-1]]

    return [load(f"o{i}") for i in range(len(LINES))], load("laptop")


def scene(voices, laptop_plays, seconds=40, speech_gain=0.4, noise=0.0006):
    """Владелец говорит в известные моменты; ноутбук, если играет, слышен в микрофоне через отражения комнаты."""
    own, lap = voices
    rng = np.random.default_rng(5)
    mic, played, truth = rng.normal(0, noise, seconds * SR), np.zeros(seconds * SR), []
    for x, at in zip(own, (4.0, 13.0, 22.0, 31.0)):
        i = int(at * SR)
        mic[i:i + len(x)] += speech_gain * x
        truth.append((at, at + len(x) / SR))
    if laptop_plays:
        for at in (0.5, 9.5, 18.0, 27.0):
            i = int(at * SR)
            played[i:i + len(lap)] += 0.6 * lap[:max(0, len(played) - i)]
        room = np.zeros(int(0.12 * SR))
        room[int(0.018 * SR)] = 0.35
        for _ in range(40):
            room[int(rng.integers(int(0.02 * SR), len(room)))] += rng.normal(0, 0.04)
        mic += np.convolve(played, room)[:len(mic)]
    return mic, played, truth


def phrases_of(dev, model, echo):
    pipe, out = Pipeline(dev.rate, dev.latency, dev.laptop, echo, model), []
    while (got := dev.read()) is not None:
        out += pipe.feed(*got)[0]
    out += pipe.finish("button")
    sec = lambda k: (pipe.mono(k) - dev.start) / 1e9
    return [(sec(p.first), sec(p.last), p) for p in out]


def covered(truth, found):
    return [max((min(b, y) - max(a, x)) / (b - a) for x, y, _ in found) if found else 0 for a, b in truth]


def test_every_phrase_is_found_on_time(voices, fake, speech_model):
    mic, _, truth = scene(voices, False)
    found = phrases_of(fake(mic), speech_model, EchoCanceller())
    assert min(covered(truth, found)) > 0.45                  # одна строка может разделиться паузой внутри неё
    for a, b in truth:
        assert min(abs(x - a) for x, _, _ in found) < 0.2     # начало фразы
        assert min(abs(y - b) for _, y, _ in found) < 0.2     # конец
    assert all(any(x < b + 0.3 and y > a - 0.3 for a, b in truth) for x, y, _ in found)


def test_laptop_alone_gives_no_phrases(voices, fake, speech_model):
    """Говорит только ноутбук: в журнале пусто. Без вычитания эта же сцена даёт фразы — значит, проверка не пустая."""
    mic, played, _ = scene(voices, True, speech_gain=0.0)
    with_echo = phrases_of(fake(mic, played), speech_model, None)
    clean = phrases_of(fake(mic, played), speech_model, EchoCanceller())
    assert len(with_echo) >= 4
    late = [f for f in clean if f[0] > 8]                     # первые секунды подавитель учится
    assert late == [], [(round(a, 1), round(b, 1)) for a, b, _ in clean]


def test_owner_is_heard_over_the_laptop(voices, fake, speech_model):
    mic, played, truth = scene(voices, True)
    found = phrases_of(fake(mic, played), speech_model, EchoCanceller())
    assert min(covered(truth, found)) > 0.45, covered(truth, found)


def test_silence_is_not_changed_in_level(voices, fake, speech_model):
    """Пока ноутбук молчит, вычитание не меняет громкость голоса больше чем на децибел."""
    mic, _, truth = scene(voices, False)
    a = phrases_of(fake(mic), speech_model, None)
    b = phrases_of(fake(mic), speech_model, EchoCanceller())
    assert len(a) == len(b)
    assert max(abs(dbfs(p.audio) - dbfs(q.audio)) for (_, _, p), (_, _, q) in zip(a, b)) < 1.0


# ---------- кнопка, база, файлы ----------
def recorder(model, dev):
    class Wall:
        def check(self): return None
        def ms(self, mono): return int(mono / 1e6) + 1_800_000_000_000
    return Recorder(model, lambda: dev, lambda: None, wall=Wall())


def wait(cond, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_button_files_and_times(voices, fake, speech_model):
    mic, _, truth = scene(voices, False)
    dev = fake(mic)
    rec = recorder(speech_model, dev)
    rec.record()
    assert wait(lambda: dev.i >= len(mic))
    st = rec.stop()
    assert st["state"] == "off"
    with store.db() as c:
        rows = c.execute("SELECT * FROM utterance ORDER BY start_ms").fetchall()
        spans = [tuple(r) for r in c.execute("SELECT state, end_ms IS NOT NULL FROM listening")]
        tape = c.execute("SELECT * FROM tape").fetchall()
    assert len(rows) >= 4 and spans == [("listening", 1)]
    base = 1_800_000_000_000 + dev.start / 1e6
    for a, _ in truth:
        assert min(abs(r["start_ms"] - base - a * 1000) for r in rows) < 200
    import hashlib
    import soundfile as sf
    for r in rows:
        f = config.DATA / r["audio"]
        assert hashlib.sha256(f.read_bytes()).hexdigest() == r["sha256"]
        assert sf.info(str(f)).samplerate == 16000
        assert r["start_ms"] - base == pytest.approx(r["first_sample"] / 16, abs=5)
    assert sum(t["samples"] for t in tape) == pytest.approx(40 * 16000, abs=16000)


def test_pause_is_not_silence(voices, fake, speech_model):
    """Пауза закрывает микрофон и видна как отрезок с причиной; запись после неё — тот же сеанс."""
    mic, _, _ = scene(voices, False)
    rec = recorder(speech_model, fake(mic))
    rec.record()
    assert wait(lambda: rec.rid is not None)
    assert rec.pause()["state"] == "paused" and rec.thread is None
    rec.open_device = lambda: fake(mic)
    rec.record()
    assert wait(lambda: rec.live)
    rec.stop()
    with store.db() as c:
        assert c.execute("SELECT COUNT(*) FROM recording").fetchone()[0] == 1
        assert [tuple(r) for r in c.execute("SELECT state, reason FROM listening ORDER BY id")][:3] == [
            ("listening", None), ("paused", "button"), ("listening", None)]


def test_no_microphone_is_said_aloud(speech_model):
    from voicejournal.devices import NoSound

    def broken():
        raise NoSound("микрофон не открылся")
    rec = recorder(speech_model, None)
    rec.open_device = broken
    rec.record()
    assert wait(lambda: rec.problem)
    assert rec.status()["state"] == "trouble" and "микрофон" in rec.status()["problem"]
    rec.stop()


def test_crash_leaves_an_honest_gap(speech_model):
    from voicejournal.clock import now_ms
    t = now_ms()
    with store.db() as c:
        rid = store.open_recording(c, t - 900_000)
        store.span(c, rid, "listening", t - 900_000)
        store.set_meta(c, "alive_ms", t - 600_000)
    rec = recorder(speech_model, None)
    assert rec.resume_after_crash() is False                  # прошло десять минут: сама запись не включается
    assert "оборвалась" in rec.status()["problem"] and rec.status()["state"] == "off"
    with store.db() as c:
        rows = [tuple(r) for r in c.execute("SELECT state, reason, start_ms, end_ms FROM listening ORDER BY id")]
        assert c.execute("SELECT stop_reason FROM recording").fetchone()[0] == "crash"
    assert rows[0] == ("listening", None, t - 900_000, t - 600_000)
    assert rows[1][:3] == ("gap", "crash", t - 600_000) and rows[1][3] >= t


def test_erase_removes_sound_and_text(voices, fake, speech_model):
    mic, _, _ = scene(voices, False)
    dev = fake(mic)
    rec = recorder(speech_model, dev)
    rec.wall.ms = lambda mono, t0=time.time(): int(t0 * 1000 - 40_000 + (mono - dev.start) / 1e6)
    rec.record()
    assert wait(lambda: dev.i >= len(mic))
    rec.stop()
    with store.db() as c:
        c.execute("INSERT INTO transcript SELECT id, 'проверка', 'слова', NULL, NULL, 0 FROM utterance")
    assert list(config.DATA.rglob("*.flac"))
    assert rec.erase(10) >= 4
    assert not list(config.DATA.rglob("*.flac"))
    with store.db() as c:
        assert [c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("utterance", "transcript", "tape", "erased")] == [0, 0, 0, 1]


def test_lost_sound_is_a_gap(voices, fake, speech_model):
    mic, _, _ = scene(voices, False)
    dev = fake(mic, lose=(8.0, 9.5))
    rec = recorder(speech_model, dev)
    rec.record()
    assert wait(lambda: dev.i >= len(mic))
    rec.stop()
    with store.db() as c:
        reasons = [r[0] for r in c.execute("SELECT reason FROM listening WHERE state='gap'")]
    assert reasons == ["lost_sound"]
