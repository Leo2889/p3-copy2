# ═══ tts_engine.py ═══════════════════════════════════════════════════════════
# ЧТО ДЕЛАЕТ : синтез речи из текста, кэш аудио, воспроизведение
# ЗАВИСИТ ОТ  : theme, loguru; pyttsx3 — необязательный пакет
# ИСПОЛЬЗУЮТ  : ui_tk, ui_qt, ui_wx, tools/features_check
# ──────────────────────────────────────────────────────────────────────
"""Озвучка произвольного текста: офлайн-движок, кэш wav, свой поток.

Почему pyttsx3, а не edge-tts или gTTS: он работает офлайн и без ключей —
на Windows это системный SAPI5. Сетевые сервисы дали бы лучшее качество, но
требуют интернета, а приложение задумано как локальный стенд сравнения GUI.

Три правила модуля
------------------
1. GUI не ждёт синтеза. ``Speech.say()`` только кладёт фразу в очередь и
   возвращает управление за микросекунды; разбором очереди занимается
   отдельный поток-демон.
2. Пакет может отсутствовать. Тогда ``say()`` возвращает ``False`` и кладёт
   в очередь событий понятное сообщение — окно показывает его в журнале,
   ровно как ``chart_live`` поступает без plotly.
3. Кэш по тексту. Первая озвучка фразы синтезирует wav в ``logs/tts``,
   повторная — просто проигрывает файл. Это же и есть «кэш аудио».

Обратная связь с окнами идёт не колбэком из потока (в Tk это небезопасно),
а через ``pop_events()``: поток складывает события, GUI-поток забирает их
в своём обычном таймере и пишет в журнал.
"""

from __future__ import annotations

import hashlib
import importlib.util
import queue
import re
import sys
import threading
import time
import wave
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np
from loguru import logger

import theme

#: Каталог кэша: по одному wav на фразу. Лежит рядом с остальными логами.
CACHE_DIR = ROOT / "logs" / "tts"

#: Предел длины фразы: синтез длинного текста занимает секунды, а поле ввода
#: в сайдбаре шириной 380 px всё равно не покажет больше.
MAX_TEXT = 300

#: Сколько миллисекунд ``say()`` имеет права занимать в GUI-потоке.
#: Значение проверяет ``tools/features_check.py`` (test_tts_nonblocking).
CALL_BUDGET_MS = 50.0
#: Сколько ждать поток синтеза. pyttsx3 при сбое не отвечает вовсе, и без
#: таймаута очередь речи вставала бы навсегда (звука больше нет).
SYNTH_TIMEOUT = 15.0

#: Пауза опроса очереди в рабочем потоке: короткая, чтобы речь стартовала сразу.
_IDLE_WAIT = 0.05

#: Кириллица: по ней выбирается голос (ru-RU против en-US).
_CYRILLIC = re.compile("[\u0400-\u04ff]")


def engine_available() -> bool:
    """Есть ли пакет pyttsx3. Не бросает исключений — этим пользуется UI."""
    return importlib.util.find_spec("pyttsx3") is not None


def status_text() -> str:
    """Строка состояния движка для сайдбара: одна и та же во всех окнах."""
    return theme.TTS_READY if engine_available() else theme.TTS_MISSING


def normalize(text: str) -> str:
    """Убирает переводы строк и хвосты: SAPI читает их как паузы и мусор."""
    return " ".join(str(text).split())[:MAX_TEXT]


def cache_path(text: str) -> Path:
    """Путь кэша для фразы. Хеш, а не имя файла: текст бывает кириллицей."""
    key = hashlib.sha1(normalize(text).lower().encode("utf-8")).hexdigest()[:16]
    return CACHE_DIR / f"{key}.wav"


#: Сколько бинов в контуре громкости. 256 точек на фразу хватает: слоги
#: видны, а буфер ряда (до 16 384 точек) интерполируется по ним без затрат.
ENV_BINS = 256


def envelope_from_wav(path, bins: int = ENV_BINS) -> np.ndarray | None:
    """Контур громкости wav: 0…1 по бинам, 1 — самый громкий слог.

    Читается стандартным ``wave`` без внешних библиотек: файл пишет сам
    движок (16-бит PCM), поэтому формат известен. Тишина между слогами даёт
    почти нули, и на графике в этих местах шум пропадает.
    """
    try:
        with wave.open(str(path), "rb") as wav:
            channels = wav.getnchannels()
            width = wav.getsampwidth()
            frames = wav.readframes(wav.getnframes())
    except (OSError, wave.Error, EOFError):
        return None
    if width != 2 or not frames:
        return None
    data = np.frombuffer(frames, dtype="<i2").astype(np.float64)
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    # Срезаем тишину по краям: движок пишет wav с длинным хвостом, и без
    # обрезки фраза занимала бы треть строки, а остальное было бы немым.
    loud = np.flatnonzero(np.abs(data) > 0.01 * float(np.abs(data).max() or 1.0))
    if loud.size > 2:
        data = data[loud[0] : loud[-1] + 1]
    if data.size < bins:
        bins = max(1, data.size)
    # RMS по равным кускам — та же величина, что меряет «уровень» звука.
    parts = np.array_split(data, bins)
    rms = np.array([float(np.sqrt(np.mean(part * part))) if part.size else 0.0
                    for part in parts])
    peak = float(rms.max()) if rms.size else 0.0
    if peak <= 0.0:
        return None
    return np.clip(rms / peak, 0.0, 1.0)


def kind_phrase(kind: str) -> str:
    """Фраза «сигнал такой-то» для привязки к переключению графика."""
    return theme.TTS_EVENT_KIND.format(kind=kind)


def diff_phrase(payload) -> str:
    """Фраза с числом разницы кадра для привязки к остановке.

    Значения берутся из ``ViewPayload.diff_stats()`` — того же метода, что
    печатает подпись «наложения» на графике. При 0% искажения там нули, и
    фраза честно говорит «0.000», а не молчит.
    """
    if payload is None:
        return theme.TTS_EVENT_NO_DIFF
    rms, peak = payload.diff_stats()
    return theme.TTS_EVENT_DIFF.format(rms=rms, peak=peak)


class Speech:
    """Очередь озвучки: свой поток, кэш wav, ничего не блокирует в GUI.

    Parameters
    ----------
    silent : bool
        Ничего не синтезировать и не проигрывать (режим проверок): очередь,
        счётчики и события работают как обычно, звука нет.
    play : bool
        Синтезировать, но не проигрывать. Так проверки убеждаются, что движок
        жив и wav пишется, не включая звук на машине пользователя.
    """

    def __init__(self, *, silent: bool = False, play: bool = True) -> None:
        self._silent = bool(silent) or not engine_available()
        self._play_enabled = bool(play)
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._events: deque[tuple[str, str]] = deque(maxlen=50)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._speaking = False
        self._count = 0
        self._errors = 0
        self._last = ""
        self._warned = False
        self._envelope: np.ndarray | None = None
        self._pending: np.ndarray | None = None
        if not self._silent:
            self._thread = threading.Thread(target=self._loop, name="tts", daemon=True)
            self._thread.start()

    # ------------------------------------------------------------- состояние
    @property
    def enabled(self) -> bool:
        """Может ли этот экземпляр реально говорить (пакет есть и не silent)."""
        return not self._silent

    @property
    def is_speaking(self) -> bool:
        with self._lock:
            return self._speaking

    @property
    def queue_size(self) -> int:
        return self._queue.qsize()

    @property
    def count(self) -> int:
        return self._count

    @property
    def errors(self) -> int:
        return self._errors

    @property
    def last_text(self) -> str:
        return self._last

    @property
    def envelope(self) -> np.ndarray | None:
        """Контур громкости последней фразы (0…1) или None, если ещё молчали."""
        return self._envelope

    def pop_envelope(self) -> np.ndarray | None:
        """Отдать контур новой фразы один раз — его забирает окно в своём таймере.

        Один раз, а не на каждом опросе: пересчёт всего ряда на каждый тик
        таймера — лишняя работа ради того же результата.
        """
        with self._lock:
            env, self._pending = self._pending, None
        return env

    def pop_events(self) -> list[tuple[str, str]]:
        """Забрать накопленные события (GUI-поток, из таймера окна)."""
        with self._lock:
            if not self._events:
                return []
            items = list(self._events)
            self._events.clear()
            return items

    # ---------------------------------------------------------------- команды
    def say(self, text: str) -> bool:
        """Поставить фразу в очередь. Возвращает False, если сказать нечем.

        Метод не блокирует: ни синтеза, ни проигрывания здесь нет.
        """
        phrase = normalize(text)
        if not phrase:
            self._emit("WARN", theme.TTS_EMPTY)
            return False
        if self._silent:
            if not self._warned:              # одно предупреждение, не спам
                self._warned = True
                self._emit("WARN", theme.TTS_MISSING)
            return False
        # Новая фраза важнее очереди: набранное десять раз подряд не должно
        # звучать десятикратно. В очереди остаётся только последняя заявка.
        self._drop_pending()
        self._queue.put_nowait(phrase)
        return True

    def wait(self, timeout: float = 15.0) -> bool:
        """Дождаться, пока очередь опустеет. Нужно проверкам, не окну."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._queue.empty() and not self.is_speaking:
                return True
            time.sleep(0.01)
        return False

    def stop(self) -> None:
        """Сбросить очередь: ещё не начатые фразы не будут сказаны."""
        self._drop_pending()

    def _drop_pending(self) -> None:
        """Убрать из очереди всё, что рабочий поток ещё не взял."""
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is None:                  # метка конца работы — вернём назад
                self._queue.put_nowait(None)
                break

    def close(self) -> None:
        """Остановить поток. Окно вызывает это при закрытии."""
        self._stop.set()
        self._queue.put_nowait(None)
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)

    # ------------------------------------------------------------ внутреннее
    def _emit(self, level: str, message: str) -> None:
        with self._lock:
            self._events.append((level, message))

    def _loop(self) -> None:
        """Рабочий поток: инициализация COM, затем разбор очереди."""
        self._init_com()
        while not self._stop.is_set():
            try:
                phrase = self._queue.get(timeout=_IDLE_WAIT)
            except queue.Empty:
                continue
            if phrase is None:
                break
            self._speak(phrase)

    @staticmethod
    def _init_com() -> None:
        """SAPI5 работает через COM: в своём потоке его нужно поднять.

        Без этого pyttsx3 падает на ``CoCreateInstance`` при первой фразе —
        именно так «озвучка не работает» выглядит в отдельном потоке.
        """
        try:
            from comtypes import CoInitialize
        except ImportError:
            return
        try:
            CoInitialize()
        except OSError:
            pass

    @staticmethod
    def _pick_voice(engine, phrase: str) -> None:
        """Русский голос для кириллицы, английский для латиницы.

        В системе обычно стоят оба (Irina и Zira). Если выбрать неверный,
        «привет» читается как набор букв — а это первое, что замечают.
        """
        want = "ru" if _CYRILLIC.search(phrase) else "en"
        try:
            voices = engine.getProperty("voices")
        except Exception:                     # noqa: BLE001
            return
        for voice in voices:
            langs = [str(lang).lower() for lang in (getattr(voice, "languages", None) or [])]
            if any(lang.startswith(want) for lang in langs):
                try:
                    engine.setProperty("voice", voice.id)
                except Exception:             # noqa: BLE001
                    pass
                return

    def _speak(self, phrase: str) -> None:
        with self._lock:
            self._speaking = True
        try:
            path = self._synth(phrase)
            # Контур отдаём окну до проигрывания: пока фраза звучит, окно уже
            # перестраивает шум по её громкости, и график «дышит» вместе с речью.
            env = envelope_from_wav(path)
            if env is not None:
                with self._lock:
                    self._envelope = env
                    self._pending = env
            if self._play_enabled and not self._play(path):
                self._say_direct(phrase)
            self._count += 1
            self._last = phrase
            logger.info("Речь: озвучено «{}»", phrase)
            self._emit("OK", theme.TTS_SAID.format(text=phrase))
        except Exception as exc:              # noqa: BLE001
            self._errors += 1
            logger.warning("Речь: синтез не удался — {}", exc)
            self._emit("ERROR", theme.TTS_FAIL.format(error=exc))
        finally:
            with self._lock:
                self._speaking = False

    def _synth(self, phrase: str) -> Path:
        """Синтез в wav с кэшем. Возвращает путь к файлу.

        Каждая фраза синтезируется в своём коротком потоке со своим движком:
        pyttsx3/SAPI5 во втором ``runAndWait`` в том же потоке не дожидается
        конца потока и висит навсегда — «озвучено» уже есть, а звука и новых
        фраз нет. Своими потоками проверено: по фразе на поток — все готовы.
        """
        path = cache_path(phrase)
        if path.is_file() and path.stat().st_size > 1024:
            return path
        CACHE_DIR.mkdir(parents=True, exist_ok=True)

        failed: list[BaseException] = []

        def work() -> None:
            try:
                self._init_com()
                import pyttsx3

                engine = pyttsx3.init()
                # Темп чуть выше системного: интерфейсные фразы короткие.
                try:
                    engine.setProperty("rate", 175)
                except Exception:             # noqa: BLE001
                    pass
                self._pick_voice(engine, phrase)
                engine.save_to_file(phrase, str(path))
                engine.runAndWait()
            except BaseException as exc:      # noqa: BLE001
                failed.append(exc)

        thread = threading.Thread(target=work, name="tts-synth", daemon=True)
        thread.start()
        thread.join(SYNTH_TIMEOUT)
        if thread.is_alive():
            raise TimeoutError(f"синтез не ответил за {SYNTH_TIMEOUT:.0f} с")
        if failed:
            raise failed[0]
        if not path.is_file() or path.stat().st_size <= 1024:
            raise RuntimeError("движок не записал wav")
        return path

    @staticmethod
    def _play(path: Path) -> bool:
        """Проиграть wav средствами Windows. На других ОС — False."""
        try:
            import winsound
        except ImportError:
            return False
        if not path.is_file() or path.stat().st_size <= 1024:
            return False
        try:
            winsound.PlaySound(str(path), winsound.SND_FILENAME)
            return True
        except Exception:                     # noqa: BLE001
            return False

    def _say_direct(self, phrase: str) -> None:
        """Запасной путь: если wav не записался — говорим напрямую движком."""
        failed: list[BaseException] = []

        def work() -> None:
            try:
                self._init_com()
                import pyttsx3

                engine = pyttsx3.init()
                self._pick_voice(engine, phrase)
                engine.say(phrase)
                engine.runAndWait()
            except BaseException as exc:      # noqa: BLE001
                failed.append(exc)

        thread = threading.Thread(target=work, name="tts-say", daemon=True)
        thread.start()
        thread.join(SYNTH_TIMEOUT)
        if thread.is_alive():
            raise TimeoutError(f"речь не ответила за {SYNTH_TIMEOUT:.0f} с")
        if failed:
            raise failed[0]
