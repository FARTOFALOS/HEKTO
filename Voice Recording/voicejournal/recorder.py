"""Запись: кнопка -> микрофон -> без звука ноутбука -> фразы -> диск и база."""
import hashlib
import os
import threading
import time
import traceback
from datetime import datetime, timezone

import numpy as np

from . import config, store
from .clock import SampleClock, WallClock, now_ms, slept_ns
from .config import RATE
from .devices import NoSound
from .phrases import HOP, Cutter
from .sound import FRAME, SILENT_DB, Resampler, dbfs

HOLD = int(0.16 * RATE)            # сколько ждать, чтобы звук колонок за тот же миг успел прийти
AHEAD_NS = 60_000_000              # звук колонок подаётся раньше эха; остальное подавитель находит сам
SILENT_MIC_MS = 8_000              # цифровая тишина дольше — микрофон заглушен
RESUME_MS = 120_000                # после сбоя запись продолжается сама, если прошло меньше


class Pipeline:
    """Один непрерывный кусок записи без базы и устройств: звук внутрь, фразы со временем наружу."""

    def __init__(self, rate, latency, laptop, echo, model):
        self.rate, self.laptop, self.echo, self.model = rate, laptop, echo, model
        self.clock, self.rs, self.cutter = SampleClock(rate, latency), Resampler(rate), Cutter()
        self.total, self.at = 0, 0                            # отсчётов устройства всего; номер первого ждущего в 16 кГц
        self.wait, self.clean, self.played = np.empty(0, np.float32), np.empty(0, np.float32), []
        self.level = -120.0
        self.tape = None                                      # сюда уходит черновая непрерывная запись
        model.reset()

    def mono(self, index):
        return self.clock.mono(index * self.rate / RATE)

    def feed(self, x, arrived_ns):
        """Возвращает (готовые фразы, потерянные миллисекунды или None)."""
        self.total += len(x)
        lost = self.clock.push(self.total, arrived_ns)
        out = []
        if lost:
            p = self.cutter.flush("gap")
            out += [p] if p else []
        self.wait = np.concatenate((self.wait, self.rs(x)))
        return out + self._run(len(self.wait) - HOLD), lost

    def finish(self, cut):
        out = self._run(len(self.wait))
        p = self.cutter.flush(cut)
        return out + ([p] if p else [])

    def _run(self, ready):
        out, used = [], 0
        while ready - used >= FRAME:
            mic = self.wait[used:used + FRAME]
            ref = self.laptop.read(self.mono(self.at) + AHEAD_NS, FRAME) if self.laptop else np.zeros(FRAME, np.float32)
            self.clean = np.concatenate((self.clean, self.echo(mic, ref) if self.echo else mic))
            self.played.append(dbfs(ref))
            used += FRAME
            self.at += FRAME
            if len(self.clean) >= HOP:
                hop, self.clean = self.clean[:HOP], self.clean[HOP:]
                loud = max(self.played)
                self.played = self.played[-1:]
                self.level = max(dbfs(hop), self.level - 2.0)
                if self.tape:
                    self.tape(self.cutter.pos, hop)
                p = self.cutter.feed(hop, self.model(hop), loud)
                if p:
                    out.append(p)
        self.wait = self.wait[used:]
        return out


class Tape:
    """Черновая запись без вырезания тишины. Нужна, чтобы найти слова, которые модель речи пропустила. Стирается сама."""

    LENGTH = 300 * RATE
    KEEP_MS = 3 * 86_400_000

    def __init__(self, stream_id, ms_of):
        self.stream_id, self.ms_of, self.file, self.row = stream_id, ms_of, None, None

    def __call__(self, sample, hop):
        import soundfile as sf
        if self.file is None:
            at = self.ms_of(sample)
            day = datetime.fromtimestamp(at / 1000, timezone.utc)
            rel = f"tape/{day:%Y-%m-%d}/{day:%H%M%S}.flac"
            path = config.DATA / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            self.file, self.first, self.n = sf.SoundFile(str(path), "w", RATE, 1, "PCM_16", format="FLAC"), sample, 0
            with store.db() as c:
                self.row = c.execute("INSERT INTO tape(stream_id, first_sample, start_ms, audio) VALUES(?,?,?,?)",
                                     (self.stream_id, sample, at, rel)).lastrowid
        self.file.write(hop)
        self.n += len(hop)
        if self.n >= self.LENGTH:
            self.close()

    def close(self):
        if self.file is None:
            return
        self.file.close()
        self.file = None
        with store.db() as c:
            c.execute("UPDATE tape SET samples=?, end_ms=? WHERE id=?", (self.n, self.ms_of(self.first + self.n), self.row))

    @staticmethod
    def drop(where, args):
        """Стирает куски черновика: и файлы, и строки."""
        with store.db() as c:
            rows = c.execute(f"SELECT id, audio FROM tape WHERE {where}", args).fetchall()
            c.executemany("DELETE FROM tape WHERE id=?", [(r["id"],) for r in rows])
        for r in rows:
            (config.DATA / r["audio"]).unlink(missing_ok=True)
        return len(rows)

    @classmethod
    def forget_old(cls):
        return cls.drop("COALESCE(end_ms, start_ms) < ?", (now_ms() - cls.KEEP_MS,))


class Recorder:
    def __init__(self, model, open_device, make_echo, wall=None):
        self.model, self.open_device, self.make_echo = model, open_device, make_echo
        self.wall = wall or WallClock()
        self.lock = threading.RLock()                         # команды кнопки выполняются по одной
        self.want, self.rid, self.thread = "off", None, None
        self.live = False                                     # звук действительно доходит
        self.since, self.heard, self.problem, self.level, self.speaking, self.device = None, None, None, -120.0, False, None
        self.clock_off = None
        self.drop = False                                     # стереть и ту фразу, что звучит сейчас

    # ---------- кнопка ----------
    def record(self):
        with self.lock:
            if self.want != "recording":
                self._join()
                self.want, self.since, self.problem = "recording", now_ms(), None
                self.thread = threading.Thread(target=self._listen, name="запись", daemon=True)
                self.thread.start()
            return self.status()

    def pause(self):
        with self.lock:
            if self.want == "recording":
                at = now_ms()
                self.want, self.since = "paused", at
                self._join()
                if self.rid is not None:
                    with store.db() as c:
                        store.span(c, self.rid, "paused", at, "button")
            return self.status()

    def stop(self, reason="button"):
        with self.lock:
            if self.want != "off":
                at = now_ms()
                self.want, self.since = "off", at
                self._join()
                if self.rid is not None:
                    with store.db() as c:
                        store.close_recording(c, self.rid, at, reason)
                self.rid = None
            return self.status()

    def _join(self):
        if self.thread:
            self.thread.join(timeout=8)
            self.thread = None

    def resume_after_crash(self):
        """При запуске службы: закрыть то, что оборвалось. Запись продолжается сама, только если прошло совсем мало."""
        with store.db() as c:
            alive = int(store.get_meta(c, "alive_ms", 0))
            at = now_ms()
            left = store.recover(c, at, alive or at)
            if left is None:
                return False
            rid, state = left
            fresh = alive and at - alive < RESUME_MS
            if state == "listening" and fresh:
                self.rid = rid
            else:
                store.close_recording(c, rid, at, "crash")
                self.problem = "Запись оборвалась " + datetime.fromtimestamp((alive or at) / 1000).strftime("%d.%m в %H:%M") + ". Нажмите «Запись»."
                return False
        self.record()
        return True

    def status(self):
        t = now_ms()
        fresh = self.live and self.heard is not None and t - self.heard < 2000
        state = self.want
        if state == "recording" and not fresh:
            state = "starting" if self.problem is None and t - self.since < 6000 else "trouble"
        return dict(state=state, since_ms=self.since, recording=self.rid, level_db=round(self.level, 1) if fresh else None,
                    speaking=bool(fresh and self.speaking), device=self.device, problem=self.problem,
                    clock_off_ms=self.clock_off, now_ms=t)

    # ---------- звук ----------
    def _listen(self):
        while self.want == "recording":
            try:
                dev = self.open_device()
            except NoSound as exc:
                self._trouble(str(exc))
                self._sleep(3)
                continue
            try:
                self._pump(dev)
            except NoSound as exc:
                self._trouble(str(exc))
                self._sleep(1)
            except Exception as exc:                          # запись не должна умирать молча
                config.LOGS.mkdir(parents=True, exist_ok=True)
                with open(config.LOGS / "recorder_errors.log", "a", encoding="utf-8") as f:
                    f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}\n{traceback.format_exc()}\n")
                self._trouble(f"сбой записи: {exc}")
                self._sleep(3)
            finally:
                self.live = False
                dev.close()

    def _sleep(self, seconds):
        end = time.monotonic() + seconds
        while self.want == "recording" and time.monotonic() < end:
            time.sleep(0.1)

    def _trouble(self, text, reason="no_sound"):
        self.problem, self.live = text, False
        if self.rid is not None:
            with store.db() as c:
                open_gap = c.execute("SELECT 1 FROM listening WHERE recording_id=? AND end_ms IS NULL AND state='gap'", (self.rid,)).fetchone()
                if not open_gap:
                    store.span(c, self.rid, "gap", min(self.heard or now_ms(), now_ms()), reason)

    def _begin(self, dev, at):
        """Первый звук дошёл: с этого мгновения журнал слушает."""
        with store.db() as c:
            if self.rid is None:
                self.rid = store.open_recording(c, at)
            store.span(c, self.rid, "listening", at)
            stream = c.execute("INSERT INTO stream(recording_id, opened_ms, device, rate, latency_ms, laptop_sound, note) VALUES(?,?,?,?,?,?,?)",
                               (self.rid, at, dev.name, dev.rate, round(dev.latency * 1000, 1), int(dev.laptop is not None), dev.no_laptop)).lastrowid
        self.device, self.problem, self.live = dev.name, None, True
        return stream

    def _pump(self, dev):
        pipe = Pipeline(dev.rate, dev.latency, dev.laptop, self.make_echo(), self.model)
        ms_of = lambda sample: self.wall.ms(pipe.mono(sample))
        stream, slept, dead_since, last_check, anchored = None, slept_ns(), None, time.monotonic(), 0
        while self.want == "recording":
            got = dev.read(0.5)
            t = now_ms()
            if got is None:
                if time.monotonic() - last_check > 2.5 and (self.heard is None or t - self.heard > 2500):
                    raise NoSound("микрофон замолчал: ноутбук спал" if slept_ns() - slept > 1_000_000_000 else "микрофон перестал присылать звук")
                continue
            x, arrived = got
            self.heard = t
            if stream is None:
                stream = self._begin(dev, self.wall.ms(arrived - int(len(x) / dev.rate * 1e9)))
                pipe.tape = Tape(stream, ms_of)
            if len(x) and not np.any(x):
                dead_since = dead_since or t
                if t - dead_since > SILENT_MIC_MS:
                    self.problem = "микрофон заглушен: приходит полная тишина"
            elif dead_since:
                dead_since, self.problem = None, None
            phrases, lost = pipe.feed(x, arrived)
            if lost:
                with store.db() as c:
                    store.lost(c, self.rid, t - int(lost), t, "lost_sound")
            for p in phrases:
                self._save(p, stream, ms_of)
            self.level, self.speaking = pipe.level, pipe.cutter.on
            if self.drop:
                pipe.cutter.flush("button")
                pipe.tape.close()
                self.drop = False
            if time.monotonic() - last_check > 5:
                last_check = time.monotonic()
                self._check(dev)
                if t - anchored > 60_000:
                    anchored = t
                    with store.db() as c:
                        mono = pipe.mono(pipe.at)
                        c.execute("INSERT OR IGNORE INTO anchor VALUES(?,?,?,?)", (stream, pipe.at, mono, self.wall.ms(mono)))
        for p in pipe.finish("button"):
            self._save(p, stream, ms_of)
        if pipe.tape:
            pipe.tape.close()

    def _check(self, dev):
        """Раз в несколько секунд: отметка «живой», скачок часов, смена наушников или колонок."""
        jump = self.wall.check()
        with store.db() as c:
            store.set_meta(c, "alive_ms", now_ms())
            if jump:
                c.execute("INSERT INTO clock_check VALUES(?,?,?,?)", (now_ms(), "step", jump, "Windows подвинула часы"))
        if dev.changed():
            raise NoSound("сменился микрофон или колонки, переключаюсь")

    def _save(self, p, stream, ms_of):
        write(self.rid, stream, p, ms_of(p.first), ms_of(p.last), self.clock_off)

    def erase(self, minutes):
        """Стереть последние минуты насовсем: звук, текст и всё вычисленное. Остаётся только отметка, что стёрто."""
        at = now_ms()
        since = at - int(minutes * 60_000)
        self.drop = self.live
        end = time.monotonic() + 2
        while self.drop and time.monotonic() < end:           # дождаться, пока закроется то, что пишется сейчас
            time.sleep(0.02)
        Tape.drop("COALESCE(end_ms, start_ms) >= ?", (since,))
        with store.db() as c:
            rows = c.execute("SELECT id, audio FROM utterance WHERE end_ms >= ?", (since,)).fetchall()
            c.execute("DELETE FROM reading WHERE utterance_id IN (SELECT id FROM utterance WHERE end_ms >= ?)", (since,))
            c.execute("DELETE FROM utterance WHERE end_ms >= ?", (since,))
            c.execute("INSERT INTO erased VALUES(?,?,?,?)", (at, since, at, len(rows)))
        for r in rows:
            (config.DATA / r["audio"]).unlink(missing_ok=True)
        return len(rows)


def write(rid, stream, p, start, end, clock_off=None):
    """Фраза на диск, потом в базу. Строка в базе появляется, только когда звук уже лежит целиком."""
    import soundfile as sf
    day = datetime.fromtimestamp(start / 1000, timezone.utc)
    rel = f"audio/{day:%Y-%m-%d}/{day:%H%M%S}-{start % 1000:03d}.flac"
    path = config.DATA / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    sf.write(str(part), p.audio, RATE, format="FLAC", subtype="PCM_16")
    digest = hashlib.sha256(part.read_bytes()).hexdigest()
    os.replace(part, path)
    said = p.audio[p.lead:p.lead + (p.last - p.first)]
    played = [e for e in p.extra if e is not None]
    loud = [e for e in played if e > SILENT_DB]
    with store.db() as c:
        return c.execute(
            "INSERT INTO utterance(recording_id,stream_id,first_sample,last_sample,start_ms,end_ms,lead_ms,speech_ms,cut,audio,sha256,rms_db,peak_db,noise_db,vad,"
            "laptop,laptop_db,clock_off_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, stream, p.first, p.last, start, end, int(p.lead * 1000 / RATE), p.speech_ms, p.cut, rel, digest, dbfs(said),
             float(20 * np.log10(max(1e-6, float(np.max(np.abs(p.audio)))))), p.noise_db, p.vad,
             len(loud) / len(played) if played else None, max(loud) if loud else None, clock_off)).lastrowid
