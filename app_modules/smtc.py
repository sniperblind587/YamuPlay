# -*- coding: utf-8 -*-
"""Медиапанель Windows (System Media Transport Controls).

Программа не занимает медиаклавиши сама, а сообщает Windows, что она плеер
и что сейчас играет. Нажатия клавиш Windows отдаёт сюда, а исполнитель и
название видны в панели громкости и в быстрых настройках.
"""
from . import debug

log = debug.get_logger("smtc")


class MediaPanel:
    def __init__(self, on_play_pause, on_stop, on_next, on_prev):
        """Подключиться к медиапанели. Если не вышло, бросает исключение,
        и медиаклавиши не работают."""
        from winrt.windows.media.playback import MediaPlayer
        from winrt.windows.media import (
            MediaPlaybackStatus,
            MediaPlaybackType,
            SystemMediaTransportControlsButton,
        )

        self._status = MediaPlaybackStatus
        self._type = MediaPlaybackType
        buttons = SystemMediaTransportControlsButton
        self._handlers = {
            buttons.PLAY: on_play_pause,
            buttons.PAUSE: on_play_pause,
            buttons.STOP: on_stop,
            buttons.NEXT: on_next,
            buttons.PREVIOUS: on_prev,
        }
        # Служебный плеер Windows нужен только как владелец медиапанели:
        # звук по-прежнему играет mpv, а свои команды плеера отключены.
        self._player = MediaPlayer()
        self._player.command_manager.is_enabled = False
        self._smtc = self._player.system_media_transport_controls
        self._smtc.is_enabled = True
        self._smtc.is_play_enabled = True
        self._smtc.is_pause_enabled = True
        self._smtc.is_stop_enabled = True
        self._smtc.is_next_enabled = True
        self._smtc.is_previous_enabled = True
        self._smtc.playback_status = self._status.STOPPED
        self._token = self._smtc.add_button_pressed(self._on_button)
        log.info("Медиапанель Windows подключена")

    def _on_button(self, sender, args):
        """Вызывается в потоке Windows: дальше передаёт вызывающий код."""
        try:
            handler = self._handlers.get(args.button)
            log.debug("Медиапанель: кнопка %s", args.button)
            if handler:
                handler()
        except Exception as exc:
            log.error("Кнопка медиапанели не обработана:\n%s", debug.exception_details(exc))

    def set_track(self, artists, title):
        try:
            updater = self._smtc.display_updater
            updater.type = self._type.MUSIC
            updater.music_properties.artist = artists or ""
            updater.music_properties.title = title or ""
            updater.update()
        except Exception as exc:
            log.debug("Медиапанель: трек не обновлён: %s", exc)

    def set_state(self, state):
        """state: playing, paused или stopped."""
        value = {
            "playing": self._status.PLAYING,
            "paused": self._status.PAUSED,
            "stopped": self._status.STOPPED,
        }.get(state)
        if value is None:
            return
        try:
            self._smtc.playback_status = value
        except Exception as exc:
            log.debug("Медиапанель: состояние не обновлено: %s", exc)

    def close(self):
        try:
            self._smtc.remove_button_pressed(self._token)
            self._smtc.display_updater.clear_all()
            self._smtc.is_enabled = False
        except Exception as exc:
            log.debug("Медиапанель закрыта с ошибкой: %s", exc)
        self._player = None
        self._smtc = None
