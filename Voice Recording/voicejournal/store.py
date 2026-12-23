"""База журнала. Смысл каждой таблицы — ONTOLOGY.md. Факты только добавляются, вычисленное можно пересобрать."""
import sqlite3
from contextlib import contextmanager

from . import config

SCHEMA_VERSION = 1

FACTS = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS recording(                    -- сеанс записи: от «Запись» до «Стоп»
  id INTEGER PRIMARY KEY, started_ms INTEGER NOT NULL, stopped_ms INTEGER, stop_reason TEXT);
CREATE TABLE IF NOT EXISTS listening(
  id INTEGER PRIMARY KEY, recording_id INTEGER NOT NULL REFERENCES recording(id),
  state TEXT NOT NULL CHECK(state IN ('listening','paused','gap')), reason TEXT,
  start_ms INTEGER NOT NULL, end_ms INTEGER);
CREATE INDEX IF NOT EXISTS listening_time ON listening(start_ms);
CREATE TABLE IF NOT EXISTS stream(                       -- одно открытие микрофона: внутри счёт отсчётов непрерывен
  id INTEGER PRIMARY KEY, recording_id INTEGER NOT NULL REFERENCES recording(id), opened_ms INTEGER NOT NULL,
  device TEXT, rate INTEGER, latency_ms REAL, laptop_sound INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS anchor(                       -- привязка счёта отсчётов к часам: по ней время можно пересчитать
  stream_id INTEGER NOT NULL REFERENCES stream(id), sample INTEGER NOT NULL, mono_ns INTEGER NOT NULL,
  utc_ms INTEGER NOT NULL, PRIMARY KEY(stream_id, sample)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS utterance(
  id INTEGER PRIMARY KEY, recording_id INTEGER NOT NULL REFERENCES recording(id),
  stream_id INTEGER NOT NULL REFERENCES stream(id), first_sample INTEGER NOT NULL, last_sample INTEGER NOT NULL,
  start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,    -- первый и последний звук речи
  lead_ms INTEGER NOT NULL,                              -- сколько тишины оставлено в файле перед речью
  speech_ms INTEGER NOT NULL, cut TEXT NOT NULL,         -- чем кончилась: pause, length, button, gap
  audio TEXT NOT NULL, sha256 TEXT NOT NULL,
  rms_db REAL, peak_db REAL, noise_db REAL, vad REAL,
  laptop REAL, laptop_db REAL,                           -- доля фразы, когда играл сам ноутбук, и как громко
  clock_off_ms REAL);                                    -- точное время минус часы ноутбука, последний замер
CREATE INDEX IF NOT EXISTS utterance_time ON utterance(start_ms);
CREATE TABLE IF NOT EXISTS tape(                         -- черновая непрерывная запись, живёт несколько дней
  id INTEGER PRIMARY KEY, stream_id INTEGER NOT NULL REFERENCES stream(id), first_sample INTEGER NOT NULL,
  samples INTEGER, start_ms INTEGER NOT NULL, end_ms INTEGER, audio TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mark(
  id INTEGER PRIMARY KEY, at_ms INTEGER NOT NULL, kind TEXT NOT NULL, note TEXT, via TEXT NOT NULL, utterance_id INTEGER);
CREATE TABLE IF NOT EXISTS bar(                          -- закрытые свечи; исправленная свеча — новая строка
  inst TEXT NOT NULL, tf INTEGER NOT NULL, open_ms INTEGER NOT NULL, seen_ms INTEGER NOT NULL,
  o REAL, h REAL, l REAL, c REAL, source TEXT, PRIMARY KEY(inst, tf, open_ms, seen_ms)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS snapshot(                     -- минутка, которая ещё шла, как она выглядела в этот миг
  inst TEXT NOT NULL, at_ms INTEGER NOT NULL, bar_ms INTEGER NOT NULL, o REAL, h REAL, l REAL, c REAL,
  PRIMARY KEY(inst, at_ms)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS focus(start_ms INTEGER PRIMARY KEY, end_ms INTEGER, app TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS clock_check(at_ms INTEGER NOT NULL, kind TEXT NOT NULL, offset_ms REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS erased(at_ms INTEGER NOT NULL, from_ms INTEGER, to_ms INTEGER, phrases INTEGER);
"""

DERIVED = """
CREATE TABLE IF NOT EXISTS transcript(
  utterance_id INTEGER NOT NULL REFERENCES utterance(id) ON DELETE CASCADE, engine TEXT NOT NULL,
  text TEXT NOT NULL, words TEXT, logprob REAL, made_ms INTEGER NOT NULL, PRIMARY KEY(utterance_id, engine));
CREATE TABLE IF NOT EXISTS voice(
  utterance_id INTEGER PRIMARY KEY REFERENCES utterance(id) ON DELETE CASCADE, version INTEGER NOT NULL,
  loud_db REAL, loud_range_db REAL, pitch_hz REAL, pitch_range_st REAL, pitch_top_hz REAL, voiced REAL,
  rate_cps REAL, pauses REAL, tilt_db REAL, harmonic REAL, made_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS emotion(
  utterance_id INTEGER NOT NULL REFERENCES utterance(id) ON DELETE CASCADE, model TEXT NOT NULL,
  neutral REAL, angry REAL, positive REAL, sad REAL, other REAL, made_ms INTEGER NOT NULL,
  PRIMARY KEY(utterance_id, model));
CREATE TABLE IF NOT EXISTS context(
  utterance_id INTEGER PRIMARY KEY REFERENCES utterance(id) ON DELETE CASCADE, version INTEGER NOT NULL,
  built_ms INTEGER NOT NULL, settled INTEGER NOT NULL,   -- 1, когда все источники уже догнали эту фразу
  facets TEXT NOT NULL, quality TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS aftermath(
  utterance_id INTEGER PRIMARY KEY REFERENCES utterance(id) ON DELETE CASCADE, version INTEGER NOT NULL,
  built_ms INTEGER NOT NULL, facets TEXT NOT NULL);
"""

READINGS = """
CREATE TABLE IF NOT EXISTS reading(
  id INTEGER PRIMARY KEY, utterance_id INTEGER, day TEXT, facet TEXT NOT NULL, value TEXT NOT NULL,
  confidence REAL, evidence TEXT NOT NULL, author TEXT NOT NULL, made_ms INTEGER NOT NULL);
"""


def connect(path=None, readonly=False):
    path = path or config.DB
    if readonly:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path, timeout=10)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("PRAGMA foreign_keys=ON")
    con.row_factory = sqlite3.Row
    return con


@contextmanager
def db(path=None):
    """Одна операция — одно соединение и одна транзакция: службой пользуются несколько потоков и отдельная программа."""
    con = connect(path)
    try:
        with con:
            yield con
    finally:
        con.close()


def init(path=None):
    with db(path) as c:
        c.executescript(FACTS + DERIVED + READINGS)
        have = c.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
        if have is None:
            c.execute("INSERT INTO meta VALUES('schema', ?)", (str(SCHEMA_VERSION),))
        elif int(have[0]) != SCHEMA_VERSION:
            raise RuntimeError(f"база другой версии: {have[0]}, программа ждёт {SCHEMA_VERSION}")


def set_meta(c, key, value):
    c.execute("INSERT INTO meta VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def get_meta(c, key, default=None):
    r = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


# ---------- сеанс записи и отрезки слушания ----------
def open_recording(c, at):
    return c.execute("INSERT INTO recording(started_ms) VALUES(?)", (at,)).lastrowid


def close_recording(c, rid, at, reason):
    end_span(c, rid, at)
    c.execute("UPDATE recording SET stopped_ms=?, stop_reason=? WHERE id=? AND stopped_ms IS NULL", (at, reason, rid))


def end_span(c, rid, at):
    c.execute("UPDATE listening SET end_ms=MAX(start_ms, ?) WHERE recording_id=? AND end_ms IS NULL", (at, rid))


def span(c, rid, state, at, reason=None):
    """Новый отрезок начинается там, где кончился прошлый: дыр без записи не бывает."""
    end_span(c, rid, at)
    c.execute("INSERT INTO listening(recording_id, state, reason, start_ms) VALUES(?,?,?,?)", (rid, state, reason, at))


def lost(c, rid, start, end, reason):
    """Короткая потеря внутри слушания: отрезок делится на «слушал — разрыв — слушаю»."""
    span(c, rid, "gap", start, reason)
    span(c, rid, "listening", end)


def recover(c, at, last_alive):
    """После аварийного закрытия. Возвращает оборванный сеанс (id, состояние) или None."""
    r = c.execute("SELECT id FROM recording WHERE stopped_ms IS NULL ORDER BY id DESC LIMIT 1").fetchone()
    if r is None:
        return None
    was = c.execute("SELECT state FROM listening WHERE recording_id=? ORDER BY id DESC LIMIT 1", (r["id"],)).fetchone()
    span(c, r["id"], "gap", last_alive, "crash")
    end_span(c, r["id"], at)
    return r["id"], (was["state"] if was else "listening")
