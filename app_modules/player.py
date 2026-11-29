# -*- coding: utf-8 -*-
"""Потоковое воспроизведение через libmpv."""
import os

from . import config
from . import debug

log = debug.get_logger("player")

REASONS = {0: "eof", 2: "stop", 3: "quit", 4: "error", 5: "redirect"}


def _as_int(value):
    """Причина окончания может прийти числом или объектом."""
    try:
        return int(value)
    except Exception:
        pass
    text = str(value).lower()
    for number, name in REASONS.items():
        if name in text:
            return number
    return -1


_closing = False


def _mpv_log(loglevel, component, message):
    """Сообщения самой библиотеки mpv."""
    if _closing:
        return
    log.debug("mpv[%s] %s: %s", loglevel, component, (message or "").strip())


def _prepare_dll_path():
    os.environ["PATH"] = config.DATA_DIR + os.pathsep + os.environ.get("PATH", "")
    add_dir = getattr(os, "add_dll_directory", None)
    if add_dir is not None:
        try:
            add_dir(config.DATA_DIR)
        except Exception:
            pass


def devices_from_mpv(value):
    """Привести список устройств библиотеки к паре «имя, подпись».

    Первым всегда идёт «По умолчанию» — то, что выбрано в самой системе,
    а за ним устройства в том порядке, в каком их отдаёт библиотека.
    """
    result = [("auto", "По умолчанию")]
    seen = set()
    for item in value or []:
        try:
            name = getattr(item, "name", None) or item["name"]
            description = getattr(item, "description", None) or item["description"]
        except Exception:
            continue
        if not name or name == "auto":
            continue
        # Другие звуковые системы (OpenAL и т.п.) выводят на те же колонки
        # и дают в списке повторы; оставляем только WASAPI.
        if not str(name).startswith("wasapi/"):
            continue
        if name in seen:
            continue
        seen.add(name)
        result.append((name, description or name))
    return result


class Player:
    def __init__(self, on_end=None, volume=70, device=None, on_devices=None):
        self._on_end = on_end
        self._on_devices = on_devices
        self._loaded = False
        self._device = device or "auto"
        self._devices = []
        self._hotplug = None

        _prepare_dll_path()
        log.info("Папка с библиотекой воспроизведения: %s", config.DATA_DIR)
        log.info("Библиотека на месте: %s", os.path.isfile(config.LIBMPV_PATH))
        import mpv

        log.info("Версия python-mpv: %s", getattr(mpv, "__version__", "неизвестна"))
        options = dict(
            video=False,
            ytdl=False,
            audio_display=False,
            cache="yes",
            demuxer_max_bytes="32MiB",
            keep_open="no",
            # Устройство берём из настроек, а не из умолчания системы: Андрей
            # выбирает его в списке на главном экране (2026-09-21).
            audio_device=self._device,
        )
        # Встроенные скрипты mpv на Lua плееру без экрана не нужны, а их
        # внутренние исключения сбивают перехватчик падений.
        quiet = dict(
            options,
            load_scripts=False,
            osc=False,
            load_stats_overlay=False,
            load_osd_console=False,
            load_auto_profiles=False,
        )
        quieter = dict(
            quiet,
            load_select=False,
            load_commands=False,
            load_positioning=False,
            load_context_menu=False,
        )
        self._mpv = None
        for extra, kwargs in (
            (quieter, dict(log_handler=_mpv_log, loglevel="info")),
            (quiet, dict(log_handler=_mpv_log, loglevel="info")),
            (options, dict(log_handler=_mpv_log, loglevel="info")),
            (options, {}),
        ):
            try:
                self._mpv = mpv.MPV(**kwargs, **extra)
                break
            except Exception as exc:
                log.warning(
                    "mpv не принял набор настроек, пробую проще:\n%s",
                    debug.exception_details(exc),
                )
        if self._mpv is None:
            raise RuntimeError("mpv не запустился ни с одним набором настроек")
        log.info("Встроенные скрипты mpv выключены: %s", "все" if extra is quieter else ("основные" if extra is quiet else "нет"))
        try:
            log.info("mpv запущен, версия: %s", self._mpv.mpv_version)
        except Exception as exc:
            log.warning("Версия mpv не прочитана: %s", exc)
        self.volume = volume
        self._register_events()
        self._follow_devices()

    def _follow_devices(self):
        """Замечать, что в системе появилось или пропало устройство звука."""
        try:
            self._mpv.observe_property("audio-device-list", self._on_device_list)
            self._hotplug = True
        except Exception as exc:
            log.debug("Слежение за устройствами не включилось: %s", exc)

    def read_devices(self):
        """Прочитать список устройств прямо сейчас, не дожидаясь события."""
        try:
            return devices_from_mpv(self._mpv.audio_device_list)
        except Exception as exc:
            log.debug("Список устройств не прочитан: %s", exc)
            return []

    def _on_device_list(self, name, value):
        self._devices = devices_from_mpv(value)
        if self._on_devices:
            try:
                self._on_devices(devices_from_mpv(value))
            except Exception as exc:
                log.warning("Список устройств не передан в окно: %s", exc)

    def devices(self):
        """Устройства звука, которые видит библиотека воспроизведения."""
        if not self._devices:
            self._devices = self.read_devices()
        if self._devices:
            return list(self._devices)
        return [("auto", "По умолчанию")]

    def device(self):
        """Что выбрано сейчас."""
        return self._device

    def set_device(self, name):
        """Переключить звук на другое устройство, не трогая играющий трек."""
        name = name or "auto"
        if name == self._device:
            return True
        try:
            self._mpv.audio_device = name
        except Exception as exc:
            log.warning("Устройство «%s» не переключилось: %s", name, exc)
            return False
        log.info("Устройство вывода: %s", name)
        self._device = name
        return True

    def _register_events(self):
        @self._mpv.event_callback("end-file")
        def _end(event):
            data = getattr(event, "data", None)
            reason = _as_int(getattr(data, "reason", None))
            log.debug("Событие end-file: причина %s (%s)", reason, REASONS.get(reason, "?"))
            if reason == 0 and self._on_end:
                self._on_end()

    def play(self, url):
        if _closing:
            log.debug("Команда play после остановки mpv пропущена")
            return
        log.info("Команда play, длина ссылки %d, начало %s", len(url or ""), (url or "")[:120])
        self._mpv.pause = False
        self._mpv.play(url)
        self._loaded = True

    def toggle_pause(self):
        if not self._loaded:
            log.debug("Команда пауза без загруженного трека")
            return False
        self._mpv.pause = not self._mpv.pause
        log.debug("Пауза теперь: %s", bool(self._mpv.pause))
        return bool(self._mpv.pause)

    def stop(self):
        log.debug("Команда stop")
        try:
            self._mpv.command("stop")
        except Exception as exc:
            log.warning("Команда stop не прошла: %s", exc)
        self._loaded = False

    def restart(self):
        if not self._loaded:
            return False
        try:
            self._mpv.seek(0, reference="absolute")
            self._mpv.pause = False
            return True
        except Exception:
            return False

    def seek(self, seconds):
        if not self._loaded:
            return False
        try:
            self._mpv.seek(seconds, reference="relative")
            return True
        except Exception:
            return False

    @property
    def volume(self):
        try:
            return int(self._mpv.volume or 0)
        except Exception:
            return 0

    @volume.setter
    def volume(self, value):
        value = max(0, min(100, int(value)))
        try:
            self._mpv.volume = value
        except Exception:
            pass

    def position(self):
        try:
            return float(self._mpv.time_pos or 0.0)
        except Exception:
            return 0.0

    def duration(self):
        try:
            return float(self._mpv.duration or 0.0)
        except Exception:
            return 0.0

    def shutdown(self):
        global _closing
        log.info("Останавливаю mpv")
        # Сначала глушим пересылку сообщений mpv в журнал, потом останавливаем:
        # иначе его поток пишет в журнал, пока объекты уже разрушаются.
        try:
            self._mpv.set_loglevel("no")
        except Exception as exc:
            log.debug("Журнал mpv не отключён: %s", exc)
        _closing = True
        self._loaded = False
        try:
            self._mpv.terminate()
        except Exception as exc:
            log.warning("mpv остановился с ошибкой: %s", exc)
