# -*- coding: utf-8 -*-
"""Журнал YamuPlay: три уровня подробности и сброс предыстории при ошибке.

Файлы лежат в папке logs рядом с программой:
  yamuplay.log        — постоянный журнал, уровень «Обычный» и выше;
  yamuplay-crash.log  — жёсткие падения интерпретатора.

Подробные записи всегда собираются в память и попадают на диск только тогда,
когда случилась ошибка: пока всё работает, диск не забивается.
"""
import collections
import faulthandler
import glob
import logging
import logging.handlers
import os
import platform
import re
import sys
import threading
import time
import traceback

LOG_DIR_NAME = "logs"
LOG_NAME = "yamuplay.log"
CRASH_NAME = "yamuplay-crash.log"
MAX_BYTES = 2 * 1024 * 1024
BACKUP_COUNT = 3
BUFFER_RECORDS = 2000
FLUSH_INTERVAL = 30.0
KEEP_DAYS = 7

LEVELS = ("normal", "verbose", "full")
LEVEL_TITLES = (
    ("normal", "Обычный"),
    ("verbose", "Подробный"),
    ("full", "Полный"),
)
LEVEL_FILE = {
    "normal": logging.INFO,
    "verbose": logging.DEBUG,
    "full": logging.DEBUG,
}
LEVEL_LIBRARY = {
    "normal": logging.WARNING,
    "verbose": logging.INFO,
    "full": logging.DEBUG,
}
LIBRARY_LOGGERS = ("urllib3", "requests", "yandex_music", "mpv", "asyncio", "PIL")

_lock = threading.RLock()
_ready = False
_log_path = ""
_crash_path = ""
_crash_file = None
_task_counter = 0
_counter_lock = threading.Lock()
_started_at = time.time()
_level = "normal"
_file_handler = None
_buffer_handler = None
_flush_lock = threading.RLock()
_last_flush_at = 0.0
_pending_timer = None
_flush_callback = None


def app_dir():
    """Папка рядом с программой: и для скрипта, и для собранного exe."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    # Модуль лежит в app_modules, а папка программы — на уровень выше, рядом с main.py.
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def logs_dir():
    """Папка logs рядом с программой."""
    folder = os.path.join(app_dir(), LOG_DIR_NAME)
    try:
        os.makedirs(folder, exist_ok=True)
    except Exception:
        return app_dir()
    return folder


def log_path():
    return _log_path or os.path.join(logs_dir(), LOG_NAME)


def crash_path():
    return _crash_path or os.path.join(logs_dir(), CRASH_NAME)


def level_title(name):
    for key, title in LEVEL_TITLES:
        if key == name:
            return title
    return name


# ── маскирование секретов ──
def _keep_head(match):
    prefix = match.group(1)
    secret = match.group(2) or ""
    return "%s%s…скрыто, длина %d" % (prefix, secret[:4], len(secret))


MASK_RULES = (
    (re.compile(r"((?:access_token|refresh_token|token)[\"']?\s*[:=]\s*[\"']?)"
                r"([A-Za-z0-9_\-\.]{8,})"), _keep_head),
    (re.compile(r"((?:OAuth|Bearer)\s+)([A-Za-z0-9_\-\.]{8,})"), _keep_head),
    (re.compile(r"([\"']Authorization[\"']\s*:\s*[\"'])([^\"']{8,})"), _keep_head),
    (re.compile(r"()(y0_[A-Za-z0-9_\-\.]{16,})"), _keep_head),
)


def mask(text):
    """Спрятать токены: журнал можно отправлять разработчику без опаски."""
    try:
        for pattern, replacement in MASK_RULES:
            text = pattern.sub(replacement, text)
    except Exception:
        pass
    return text


class MaskingFormatter(logging.Formatter):
    def format(self, record):
        return mask(logging.Formatter.format(self, record))


class _StreamToLog(object):
    """Перехват print и сообщений библиотек в стандартные потоки."""

    def __init__(self, logger, level, original=None):
        self._logger = logger
        self._level = level
        self._original = original
        self._buffer = ""

    def write(self, text):
        try:
            if self._original is not None:
                self._original.write(text)
        except Exception:
            pass
        try:
            self._buffer += text
            while "\n" in self._buffer:
                line, self._buffer = self._buffer.split("\n", 1)
                if line.strip():
                    self._logger.log(self._level, line.rstrip())
        except Exception:
            pass
        return len(text)

    def flush(self):
        try:
            if self._original is not None:
                self._original.flush()
        except Exception:
            pass
        try:
            if self._buffer.strip():
                self._logger.log(self._level, self._buffer.rstrip())
        except Exception:
            pass
        self._buffer = ""

    def isatty(self):
        return False

    def fileno(self):
        if self._original is not None and hasattr(self._original, "fileno"):
            return self._original.fileno()
        raise OSError("нет файлового дескриптора")


LIBRARY_MESSAGE_LIMIT = 2000


class LibraryTrimFilter(logging.Filter):
    """Ответы библиотек целиком забивают журнал: оставляю начало."""

    def filter(self, record):
        try:
            if record.name.split(".")[0] in LIBRARY_LOGGERS:
                text = record.getMessage()
                if len(text) > LIBRARY_MESSAGE_LIMIT:
                    record.msg = "%s … [обрезано, всего %d знаков]" % (
                        text[:LIBRARY_MESSAGE_LIMIT], len(text))
                    record.args = None
        except Exception:
            pass
        return True


class BufferHandler(logging.Handler):
    """Кольцевой буфер подробных записей: на диск только при ошибке."""

    def __init__(self, capacity=BUFFER_RECORDS):
        logging.Handler.__init__(self, logging.DEBUG)
        self._records = collections.deque(maxlen=capacity)
        self._store = True
        self._guard = threading.RLock()

    def set_store(self, store):
        with self._guard:
            self._store = bool(store)
            if not store:
                self._records.clear()

    def emit(self, record):
        try:
            with self._guard:
                if self._store:
                    self._records.append(self._clone(record))
            if record.levelno >= logging.ERROR:
                _request_flush(record.name, record.levelno >= logging.CRITICAL)
        except Exception:
            pass

    def take(self):
        with self._guard:
            items = list(self._records)
            self._records.clear()
        return items

    def count(self):
        with self._guard:
            return len(self._records)

    @staticmethod
    def _clone(record):
        """Копия записи с уже подставленными значениями."""
        data = dict(record.__dict__)
        try:
            data["msg"] = record.getMessage()
        except Exception:
            data["msg"] = str(record.msg)
        data["args"] = None
        if record.exc_info:
            try:
                data["exc_text"] = "".join(
                    traceback.format_exception(*record.exc_info)
                )
            except Exception:
                data["exc_text"] = None
            data["exc_info"] = None
        return logging.makeLogRecord(data)


def set_flush_callback(callback):
    """Кого позвать после сброса буфера на диск: окно с сообщением."""
    global _flush_callback
    _flush_callback = callback


def _service_record(message, level=logging.ERROR):
    return logging.makeLogRecord(
        {
            "name": "debug",
            "levelno": level,
            "levelname": logging.getLevelName(level),
            "msg": message,
            "args": None,
            "funcName": "flush",
            "lineno": 0,
            "created": time.time(),
            "threadName": threading.current_thread().name,
        }
    )


_pending_notify = False


def _request_flush(reason="", notify=False):
    """Сбросить буфер, но не чаще одного раза в FLUSH_INTERVAL секунд.

    Окно с просьбой прислать журнал показываем только при настоящем сбое.
    """
    global _pending_timer, _pending_notify
    with _flush_lock:
        if notify:
            _pending_notify = True
        waiting = FLUSH_INTERVAL - (time.time() - _last_flush_at)
        if _last_flush_at and waiting > 0:
            if _pending_timer is None:
                _pending_timer = threading.Timer(waiting, _timer_flush, args=(reason,))
                _pending_timer.daemon = True
                _pending_timer.start()
            return
        notify = _pending_notify
        _pending_notify = False
    _do_flush(reason, notify=notify)


def _timer_flush(reason):
    global _pending_timer, _pending_notify
    with _flush_lock:
        _pending_timer = None
        notify = _pending_notify
        _pending_notify = False
    _do_flush(reason, notify=notify)


def _do_flush(reason="", notify=True):
    """Записать накопленную предысторию в файл и позвать обработчик."""
    global _last_flush_at
    with _flush_lock:
        _last_flush_at = time.time()
    records = _buffer_handler.take() if _buffer_handler is not None else []
    written = 0
    if _file_handler is not None:
        try:
            if records:
                _file_handler.emit(
                    _service_record(
                        "── Зафиксирована ошибка (%s), пишу подробности из памяти: "
                        "%d записей ──" % (reason or "без названия", len(records))
                    )
                )
                for record in records:
                    try:
                        _file_handler.emit(record)
                        written += 1
                    except Exception:
                        pass
                _file_handler.emit(
                    _service_record("── Конец подробностей из памяти ──")
                )
            _file_handler.flush()
        except Exception:
            pass
    callback = _flush_callback
    if notify and callback is not None:
        try:
            callback(log_path(), reason, written)
        except Exception:
            pass
    return written


def flush_buffer(reason="по требованию", notify=False):
    """Принудительно записать предысторию: для пункта меню."""
    return _do_flush(reason, notify=notify)


def cleanup_old_logs(days=KEEP_DAYS):
    """Удалить журналы старше недели, чтобы папка не росла бесконечно."""
    removed = []
    try:
        folder = logs_dir()
        border = time.time() - days * 86400
        keep = {os.path.abspath(log_path()), os.path.abspath(crash_path())}
        for path in glob.glob(os.path.join(folder, "*.log*")):
            try:
                if os.path.abspath(path) in keep:
                    continue
                if os.path.getmtime(path) < border:
                    os.remove(path)
                    removed.append(os.path.basename(path))
            except Exception:
                continue
    except Exception:
        pass
    return removed


def current_level():
    return _level


def set_level(name):
    """Переключить подробность журнала прямо во время работы."""
    global _level
    name = (name or "normal").strip().lower()
    if name not in LEVELS:
        name = "normal"
    setup()
    with _lock:
        _level = name
        if _file_handler is not None:
            _file_handler.setLevel(LEVEL_FILE[name])
        for logger_name in LIBRARY_LOGGERS:
            try:
                logging.getLogger(logger_name).setLevel(LEVEL_LIBRARY[name])
            except Exception:
                pass
        try:
            import http.client

            http.client.HTTPConnection.debuglevel = 1 if name == "full" else 0
        except Exception:
            pass
        if _buffer_handler is not None:
            # В полном режиме всё и так пишется на диск, память не копим.
            _buffer_handler.set_store(name != "full")
    logging.getLogger("debug").info(
        "Уровень журнала: %s (%s), файл %s", name, level_title(name), log_path()
    )
    return name


def setup(level=None):
    """Включить журнал. Вызывается автоматически при первом get_logger."""
    global _ready, _log_path, _crash_path, _crash_file, _file_handler, _buffer_handler
    with _lock:
        if _ready:
            if level:
                set_level(level)
            return _log_path
        _ready = True
        folder = logs_dir()
        _log_path = os.path.join(folder, LOG_NAME)
        _crash_path = os.path.join(folder, CRASH_NAME)

        formatter = MaskingFormatter(
            "%(asctime)s.%(msecs)03d %(levelname)-8s [%(threadName)s] "
            "%(name)s.%(funcName)s:%(lineno)d | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        root = logging.getLogger()
        root.setLevel(logging.DEBUG)

        try:
            _file_handler = logging.handlers.RotatingFileHandler(
                _log_path,
                maxBytes=MAX_BYTES,
                backupCount=BACKUP_COUNT,
                encoding="utf-8",
            )
        except Exception:
            _file_handler = logging.FileHandler(_log_path, encoding="utf-8")
        _file_handler.setLevel(logging.INFO)
        _file_handler.setFormatter(formatter)
        _file_handler.addFilter(LibraryTrimFilter())
        root.addHandler(_file_handler)

        _buffer_handler = BufferHandler()
        _buffer_handler.setFormatter(formatter)
        _buffer_handler.addFilter(LibraryTrimFilter())
        root.addHandler(_buffer_handler)

        original_stdout = sys.stdout
        original_stderr = sys.stderr
        # В консоль журнал не дублируем: она нужна только при запуске с ключом
        # --console (или переменной YAMUPLAY_CONSOLE=1).
        want_console = "--console" in sys.argv or os.environ.get(
            "YAMUPLAY_CONSOLE"
        ) in ("1", "true", "True")
        if want_console and original_stderr is not None:
            console = logging.StreamHandler(original_stderr)
            console.setLevel(logging.INFO)
            console.setFormatter(formatter)
            root.addHandler(console)

        sys.stdout = _StreamToLog(
            logging.getLogger("stdout"), logging.DEBUG, original_stdout
        )
        sys.stderr = _StreamToLog(
            logging.getLogger("stderr"), logging.ERROR, original_stderr
        )

        try:
            _crash_file = open(_crash_path, "a", encoding="utf-8", buffering=1)
            faulthandler.enable(file=_crash_file, all_threads=False)
        except Exception:
            pass

        logging.getLogger("debug").info("Журнал открыт: %s", _log_path)
        removed = cleanup_old_logs()
        if removed:
            logging.getLogger("debug").info(
                "Удалены старые журналы (старше %d дней): %r", KEEP_DAYS, removed
            )
    set_level(level or _level)
    return _log_path


def get_logger(name):
    setup()
    return logging.getLogger(name)


def next_task_id():
    global _task_counter
    with _counter_lock:
        _task_counter += 1
        return _task_counter


def install_hooks():
    """Ловить исключения, которые обычно уходят в пустоту."""
    log = get_logger("crash")

    def main_hook(exc_type, exc_value, exc_tb):
        log.critical(
            "Необработанное исключение:\n%s",
            "".join(traceback.format_exception(exc_type, exc_value, exc_tb)),
        )

    sys.excepthook = main_hook

    if hasattr(threading, "excepthook"):

        def thread_hook(args):
            log.critical(
                "Исключение в потоке %s:\n%s",
                getattr(getattr(args, "thread", None), "name", "?"),
                "".join(
                    traceback.format_exception(
                        args.exc_type, args.exc_value, args.exc_traceback
                    )
                ),
            )

        threading.excepthook = thread_hook

    if hasattr(sys, "unraisablehook"):

        def unraisable_hook(args):
            log.critical(
                "Исключение без обработчика в объекте %r:\n%s",
                getattr(args, "object", None),
                "".join(
                    traceback.format_exception(
                        args.exc_type, args.exc_value, args.exc_traceback
                    )
                ),
            )

        sys.unraisablehook = unraisable_hook

    log.debug("Перехватчики исключений установлены")


def guarded(func, name="обработчик"):
    """Обёртка для вызовов в потоке интерфейса: падение попадёт в журнал."""
    log = get_logger("ui")

    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception:
            log.critical(
                "Сбой в «%s», цепочка прервана:\n%s", name, traceback.format_exc()
            )
            raise

    return wrapper


def memory_mb():
    """Занятая процессом память в мегабайтах."""
    try:
        if os.name == "nt":
            import ctypes
            import ctypes.wintypes as wintypes

            class Counters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = Counters()
            counters.cb = ctypes.sizeof(Counters)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ok = ctypes.windll.psapi.GetProcessMemoryInfo(
                handle, ctypes.byref(counters), counters.cb
            )
            if ok:
                return counters.WorkingSetSize / (1024.0 * 1024.0)
        else:
            import resource

            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    except Exception:
        pass
    return 0.0


def disk_free_mb(path):
    """Свободное место в папке в мегабайтах."""
    try:
        import shutil

        target = path
        while target and not os.path.isdir(target):
            parent = os.path.dirname(target)
            if parent == target:
                break
            target = parent
        return shutil.disk_usage(target or ".").free / (1024.0 * 1024.0)
    except Exception:
        return -1.0


def open_files_count():
    """Сколько дескрипторов держит процесс: ловим утечки соединений."""
    try:
        if os.name == "nt":
            import ctypes

            count = ctypes.c_ulong(0)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.kernel32.GetProcessHandleCount(
                handle, ctypes.byref(count)
            ):
                return int(count.value)
        else:
            return len(os.listdir("/proc/self/fd"))
    except Exception:
        pass
    return -1


def brief(value, limit=200):
    """Короткое описание результата задачи."""
    try:
        if value is None:
            return "None"
        if isinstance(value, (list, tuple, set, dict)):
            return "%s(%d)" % (type(value).__name__, len(value))
        text = repr(value)
        if len(text) > limit:
            text = text[:limit] + "..."
        return text
    except Exception:
        return "<нечитаемый результат>"


def describe_track(track):
    """Всё, что известно о треке, одной строкой."""
    if track is None:
        return "трек не задан"
    parts = []
    for field in (
        "id",
        "real_id",
        "track_id",
        "title",
        "version",
        "available",
        "available_for_premium_users",
        "available_full_without_permission",
        "available_as_rbt",
        "content_warning",
        "duration_ms",
        "file_size",
        "type",
        "error",
        "best",
        "lyrics_available",
        "remember_position",
    ):
        try:
            value = getattr(track, field, None)
        except Exception as exc:
            value = "<ошибка чтения: %s>" % exc
        if value is not None:
            parts.append("%s=%r" % (field, value))
    try:
        artists = getattr(track, "artists", None)
        if artists:
            parts.append("artists=%r" % (list(track.artists_name()),))
    except Exception as exc:
        parts.append("artists=<ошибка: %s>" % exc)
    try:
        albums = getattr(track, "albums", None) or []
        if albums:
            first = albums[0]
            parts.append(
                "album=%r album_id=%r"
                % (getattr(first, "title", None), getattr(first, "id", None))
            )
    except Exception as exc:
        parts.append("album=<ошибка: %s>" % exc)
    return ", ".join(parts)


def describe_download_info(infos):
    """Список доступных вариантов скачивания трека."""
    result = []
    for info in infos or []:
        try:
            result.append(
                "codec=%s bitrate=%s gain=%s preview=%s container=%s"
                % (
                    getattr(info, "codec", None),
                    getattr(info, "bitrate_in_kbps", None),
                    getattr(info, "gain", None),
                    getattr(info, "preview", None),
                    getattr(info, "container", None),
                )
            )
        except Exception as exc:
            result.append("<ошибка чтения варианта: %s>" % exc)
    return "; ".join(result) or "вариантов нет"


def exception_details(exc):
    """Тип, текст, поля и ответ сервера, если он есть."""
    lines = ["%s: %s" % (type(exc).__name__, exc), "repr: %r" % (exc,)]
    try:
        args = getattr(exc, "args", None)
        if args:
            lines.append("args: %r" % (args,))
    except Exception:
        pass
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            lines.append("HTTP %s %s" % (getattr(response, "status_code", "?"), getattr(response, "reason", "")))
            lines.append("url: %s" % getattr(response, "url", ""))
            lines.append("headers: %r" % (dict(getattr(response, "headers", {}) or {}),))
            body = getattr(response, "text", "") or ""
            lines.append("body: %s" % body[:2000])
        except Exception as read_error:
            lines.append("ответ прочитать не удалось: %s" % read_error)
    for field in ("code", "name", "message", "error", "request"):
        try:
            value = getattr(exc, field, None)
        except Exception:
            value = None
        if value is not None:
            lines.append("%s: %r" % (field, value))
    tb = getattr(exc, "__traceback__", None)
    if tb is not None:
        lines.append("".join(traceback.format_exception(type(exc), exc, tb)))
    else:
        lines.append(traceback.format_exc())
    return "\n".join(lines)


def dump_threads(logger=None, reason=""):
    """Снимок стеков всех потоков: видно, где программа застряла."""
    log = logger or get_logger("threads")
    try:
        frames = sys._current_frames()
        names = {t.ident: t.name for t in threading.enumerate()}
        chunks = ["Снимок потоков (%s), всего %d" % (reason or "по требованию", len(frames))]
        for ident, frame in frames.items():
            chunks.append(
                "--- поток %s (%s) ---\n%s"
                % (names.get(ident, "?"), ident, "".join(traceback.format_stack(frame)))
            )
        log.debug("\n".join(chunks))
    except Exception:
        log.debug("Снимок потоков не получился:\n%s", traceback.format_exc())


def module_version(name):
    if name == "mpv":
        for folder in (os.path.join(app_dir(), "data"), app_dir()):
            if os.path.isdir(folder) and folder not in os.environ.get("PATH", ""):
                os.environ["PATH"] = folder + os.pathsep + os.environ.get("PATH", "")
                add_dir = getattr(os, "add_dll_directory", None)
                if add_dir is not None:
                    try:
                        add_dir(folder)
                    except Exception:
                        pass
    try:
        module = __import__(name)
        return getattr(module, "__version__", None) or getattr(module, "VERSION", None) or "есть"
    except Exception as exc:
        return "нет (%s)" % exc


def log_environment(extra=None):
    """Шапка журнала: окружение, версии, пути."""
    log = get_logger("env")
    log.info("=" * 70)
    log.info("YamuPlay: запуск")
    log.info("Время запуска: %s", time.strftime("%Y-%m-%d %H:%M:%S"))
    log.info("Уровень журнала: %s (%s)", _level, level_title(_level))
    log.info("Журнал: %s", log_path())
    log.info("Журнал падений: %s", crash_path())
    log.info("Python: %s", sys.version.replace("\n", " "))
    log.info("Разрядность: %s, реализация: %s", platform.architecture()[0], platform.python_implementation())
    log.info("Система: %s %s (%s)", platform.system(), platform.release(), platform.version())
    log.info("Машина: %s, процессор: %s", platform.machine(), platform.processor())
    log.info("Исполняемый файл: %s", sys.executable)
    log.info("Собранная сборка: %s", bool(getattr(sys, "frozen", False)))
    log.info("Папка программы: %s", app_dir())
    log.info("Рабочая папка: %s", os.getcwd())
    log.info("Кодировка файловой системы: %s", sys.getfilesystemencoding())
    log.info("Аргументы запуска: %r", sys.argv)
    log.info("Предел рекурсии: %d", sys.getrecursionlimit())
    for name in ("wx", "yandex_music", "mpv", "mutagen", "requests", "urllib3", "certifi"):
        log.info("Версия %s: %s", name, module_version(name))
    for name in ("PATH", "TEMP", "USERPROFILE", "PYTHONPATH", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
        log.info("Переменная %s: %s", name, os.environ.get(name, "не задана"))
    log.info("Память: %.1f МБ, дескрипторов: %s", memory_mb(), open_files_count())
    if extra:
        for key, value in extra.items():
            log.info("%s: %s", key, value)
    log.info("=" * 70)


def uptime():
    return time.time() - _started_at
