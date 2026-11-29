# -*- coding: utf-8 -*-
"""Яндекс Музыка — портативный клиент."""
import copy
import logging
import inspect
import os
import re
import random
import sys
import threading
import time
import traceback
import uuid
import webbrowser

import wx
import wx.adv

from app_modules import config, debug, single_instance, ymclient
from app_modules.ymclient import SearchItem, display_line

log = debug.get_logger("main")

APP_NAME = "YamuPlay"
APP_VERSION = "3.0"
APP_TITLE = "%s %s" % (APP_NAME, APP_VERSION)
SEC_LIKED = 0
SEC_SEARCH = 1
SEC_CHART = 2
SEC_RECOMMEND = 3
SEC_WAVE = 4
SEC_DISLIKES = 5

MODE_OFF = "off"
MODE_SHUFFLE = "shuffle"
MODE_RANDOM = "random"
WAVE_QUEUE_MAX = 50

# Откуда идёт прослушивание: это видит Яндекс в отчётах.
PLAY_SOURCES = {
    SEC_LIKED: "desktop_win-own_tracks",
    SEC_SEARCH: "desktop_win-search",
    SEC_CHART: "desktop_win-chart",
    SEC_RECOMMEND: "desktop_win-personal_playlist",
    SEC_WAVE: "desktop_win-radio-user-onyourwave",
    SEC_DISLIKES: "desktop_win-own_tracks",
}
WAVE_FROM = "desktop_win-radio-user-onyourwave"
SECTIONS = [
    "Мне нравится",
    "Поиск",
    "Чарт",
    "Рекомендации",
    "Моя волна",
    "Дизлайки",
]
LIKED_CATEGORIES = [
    ("Треки", "tracks"),
    ("Плейлисты", "playlists"),
    ("Альбомы", "albums"),
    ("Исполнители", "artists"),
    ("Подкасты", "podcasts"),
    ("Аудиокниги", "books"),
]
DISLIKES_CATEGORIES = [
    ("Треки", "disliked_tracks"),
    ("Исполнители", "disliked_artists"),
]
NAV_ITEM_KINDS = ("liked_cat", "dislikes_cat", "chart")
NOTIFICATION_MODES = (
    ("tray", "В системном трее"),
    ("dialog", "Диалоговым окном"),
)
NOTIFICATION_MODE_KEYS = [key for key, _title in NOTIFICATION_MODES]
# Сколько треков держать в волне: лента бесконечная, в списке — последние.
WAVE_KEEP = 50
WAVE_MIN_LEFT = 3
CHARTS = [
    ("Россия", "russia"),
    ("Мир", "world"),
    ("Казахстан", "kazakhstan"),
    ("Беларусь", "belarus"),
    ("Узбекистан", "uzbekistan"),
    ("Армения", "armenia"),
    ("Грузия", "georgia"),
    ("Азербайджан", "azerbaijan"),
    ("Кыргызстан", "kyrgyzstan"),
    ("Таджикистан", "tajikistan"),
    ("Туркменистан", "turkmenistan"),
]
STREAM_CACHE_TTL = 120
# Пункт меню трека для перехода к его альбому, подкасту или книге.
GO_TO_ALBUM = {
    "album": "Перейти к альбому",
    "podcast": "Перейти к подкасту",
    "book": "Перейти к книге",
}


def go_to_album_title(album_item):
    """Заголовок пункта меню для перехода к релизу трека."""
    if album_item is None:
        return "Перейти к альбому"
    if album_item.kind in ("podcast", "book"):
        return GO_TO_ALBUM.get(album_item.kind, "Перейти к альбому")
    rel = ymclient.album_type_title(album_item.obj)
    if rel == "Сингл":
        return "Перейти к синглу"
    if rel == "Сборник":
        return "Перейти к сборнику"
    return "Перейти к альбому"


def download_release_title(item):
    """Название пункта меню для скачивания альбома, сингла или сборника."""
    if item is not None and getattr(item, "kind", None) == "album":
        rel = ymclient.album_type_title(getattr(item, "obj", item))
        if rel == "Сингл":
            return "Скачать сингл"
        if rel == "Сборник":
            return "Скачать сборник"
    return "Скачать альбом"


def clean_single_line_text(text):
    """Заменить переводы строк и табуляции пробелами для однострочных полей."""
    if not text:
        return ""
    cleaned = re.sub(r"[\r\n\t]+", " ", str(text))
    return re.sub(r" {2,}", " ", cleaned)


def force_foreground_window(window):
    """Поднять окно на передний план в Windows всеми доступными способами."""
    if not window:
        return
    try:
        window.Raise()
    except Exception:
        pass
    if sys.platform != "win32":
        return
    try:
        import ctypes

        hwnd = int(window.GetHandle() or 0)
        if not hwnd:
            return
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        fg_hwnd = user32.GetForegroundWindow()
        fg_tid = user32.GetWindowThreadProcessId(ctypes.c_void_p(fg_hwnd), None) if fg_hwnd else 0
        cur_tid = kernel32.GetCurrentThreadId()
        attached = False
        if fg_tid and cur_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
        try:
            user32.ShowWindow(ctypes.c_void_p(hwnd), 9)  # SW_RESTORE
            user32.BringWindowToTop(ctypes.c_void_p(hwnd))
            user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
            user32.SetActiveWindow(ctypes.c_void_p(hwnd))
        finally:
            if attached:
                user32.AttachThreadInput(fg_tid, cur_tid, False)
    except Exception:
        single_instance.bring_to_front(window.GetHandle())
# Сколько недоступных треков подряд очередь пропускает сама, прежде чем встать.
AUTO_SKIP_LIMIT = 10
STREAM_CACHE_LIMIT = 200


def track_key(track):
    """Устойчивый ключ трека или найденного элемента."""
    if track is None:
        return None
    if isinstance(track, SearchItem):
        return track.key
    key = getattr(track, "id", None)
    if key is None:
        return "obj:%d" % id(track)
    return str(key).split(":")[0]


def filter_tracks(tracks, query):
    """Оставить треки, где запрос встречается в строке «Исполнитель - Название»."""
    query = (query or "").strip().casefold()
    if not query:
        return list(tracks)
    result = []
    for track in tracks:
        if isinstance(track, SearchItem):
            searchable = track.line
        else:
            artists, title = ymclient.track_title(track)
            searchable = "%s - %s" % (artists, title)
        if query in searchable.casefold():
            result.append(track)
    return result


# Программа закрывается: ответы фоновых задач больше не доставляем в окно,
# иначе они трогают уже разрушенные элементы и остановленный плеер.
APP_CLOSING = threading.Event()


def _ui_call(func, name):
    guarded = debug.guarded(func, name)

    def wrapper(*args, **kwargs):
        if APP_CLOSING.is_set():
            log.debug("«%s» пропущен: программа закрывается", name)
            return None
        return guarded(*args, **kwargs)

    return wrapper


def _wants_report(func):
    """Принимает ли задача отчёт о ходе работы: смотрю на её подпись,
    а не на то, передали ли отмену."""
    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)
        for p in params
    )


def run_bg(func, on_ok, on_err, name="фоновая задача", on_progress=None, cancel_event=None):
    """Выполнить в фоне, результат вернуть в поток интерфейса."""
    task_id = debug.next_task_id()
    log.debug("Задача #%d «%s»: создана", task_id, name)

    def worker():
        started = time.time()
        log.debug(
            "Задача #%d «%s»: старт, потоков в процессе %d",
            task_id,
            name,
            threading.active_count(),
        )

        def report(*values):
            if cancel_event and cancel_event.is_set():
                log.debug("Задача #%d «%s»: отменена во время работы", task_id, name)
                return False
            if on_progress:
                payload = values[0] if len(values) == 1 else values
                wx.CallAfter(
                    _ui_call(on_progress, "%s: прогресс" % name), payload
                )
            return True

        try:
            result = func(report) if _wants_report(func) else func()
        except Exception as exc:
            log.error(
                "Задача #%d «%s»: ошибка через %.3f с:\n%s",
                task_id,
                name,
                time.time() - started,
                debug.exception_details(exc),
            )
            if cancel_event and cancel_event.is_set():
                log.debug("Задача #%d «%s»: ошибка отброшена, задача отменена", task_id, name)
                return
            wx.CallAfter(_ui_call(on_err, "%s: обработчик ошибки" % name), exc)
        else:
            log.debug(
                "Задача #%d «%s»: готово за %.3f с, результат %s",
                task_id,
                name,
                time.time() - started,
                debug.brief(result),
            )
            if cancel_event and cancel_event.is_set():
                log.debug("Задача #%d «%s»: результат отброшен, задача отменена", task_id, name)
                return
            wx.CallAfter(_ui_call(on_ok, "%s: обработчик результата" % name), result)

    threading.Thread(target=worker, daemon=True, name="bg-" + name).start()


class SingleLineTextCtrl(wx.TextCtrl):
    """Однострочное поле ввода: при вставке заменяет переводы строк пробелами."""

    def __init__(self, *args, **kwargs):
        wx.TextCtrl.__init__(self, *args, **kwargs)
        self.Bind(wx.EVT_TEXT_PASTE, self._on_paste)

    def _on_paste(self, event):
        text = None
        if wx.TheClipboard.Open():
            try:
                data = wx.TextDataObject()
                if wx.TheClipboard.GetData(data):
                    text = data.GetText()
            finally:
                wx.TheClipboard.Close()
        if text is None or ("\n" not in text and "\r" not in text and "\t" not in text):
            event.Skip()
            return
        self.WriteText(clean_single_line_text(text))


class CodeField(wx.TextCtrl):
    """Поле кода: настоящий редактор только для чтения."""

    def __init__(self, parent, size=(220, -1)):
        wx.TextCtrl.__init__(
            self,
            parent,
            size=size,
            style=wx.TE_CENTRE | wx.TE_READONLY,
        )

    def AcceptsFocus(self):
        return True

    def AcceptsFocusFromKeyboard(self):
        """Поле только для чтения по умолчанию выпадает из обхода по Tab."""
        return True

    def set_code(self, text):
        self.ChangeValue(clean_single_line_text(text or ""))
        self.SetSelection(-1, -1)


class AuthChoiceDialog(wx.Dialog):
    """Выбор способа входа: код устройства или браузер."""

    def __init__(self, parent):
        wx.Dialog.__init__(self, parent, title="Выберите способ входа")
        self.choice = None

        panel = wx.Panel(self)
        info = wx.StaticText(
            panel,
            label=(
                "Вход по коду подходит аккаунтам любой страны.\n"
                "Вход через браузер — дополнительный способ."
            ),
        )
        self.device_btn = wx.Button(panel, label="Войти по &коду (рекомендуется)")
        self.device_btn.SetDefault()
        self.SetDefaultItem(self.device_btn)
        self.browser_btn = wx.Button(panel, label="Войти через &браузер")
        cancel_btn = wx.Button(panel, wx.ID_CANCEL)
        self.SetEscapeId(wx.ID_CANCEL)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(info, 0, wx.ALL, 8)
        sizer.Add(self.device_btn, 0, wx.ALL | wx.EXPAND, 8)
        sizer.Add(self.browser_btn, 0, wx.ALL | wx.EXPAND, 8)
        sizer.Add(cancel_btn, 0, wx.ALL | wx.ALIGN_CENTER, 8)
        panel.SetSizer(sizer)
        sizer.Fit(self)
        self.Centre()

        self.device_btn.Bind(wx.EVT_BUTTON, self.on_device)
        self.browser_btn.Bind(wx.EVT_BUTTON, self.on_browser)
        self.device_btn.SetFocus()

    def on_device(self, event):
        self.choice = "device"
        self.EndModal(wx.ID_OK)

    def on_browser(self, event):
        self.choice = "browser"
        self.EndModal(wx.ID_OK)


class LoginDialog(wx.Dialog):
    """Вход по коду устройства: работает с аккаунтами любой страны."""

    def __init__(self, parent):
        wx.Dialog.__init__(self, parent, title="Вход в Яндекс")
        self.token = None
        self.refresh_token = None
        self.expires_in = None
        self.cancel_event = threading.Event()
        self.verification_url = ""

        panel = wx.Panel(self)
        info = wx.StaticText(
            panel,
            label=(
                "1. Нажмите кнопку Открыть страницу входа.\n"
                "2. Введите там код подтверждения из поля ниже.\n"
                "3. Подтвердите вход, окно закроется само. F5 — новый код."
            ),
        )
        code_label = wx.StaticText(panel, label="&Код подтверждения:")
        self.code_field = CodeField(panel)
        self.code_field.SetName("Код подтверждения")
        self.open_btn = wx.Button(panel, label="&Открыть страницу входа")
        self.open_btn.SetDefault()
        self.SetDefaultItem(self.open_btn)
        self.open_btn.Enable(False)
        self.status = wx.StaticText(panel, label="Получаю код...")
        self.status.SetName("Состояние входа")
        cancel_btn = wx.Button(panel, wx.ID_CANCEL)
        self.SetEscapeId(wx.ID_CANCEL)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(info, 0, wx.ALL, 8)
        sizer.Add(code_label, 0, wx.LEFT | wx.TOP, 8)
        sizer.Add(self.code_field, 0, wx.ALL, 8)
        sizer.Add(self.open_btn, 0, wx.ALL, 8)
        sizer.Add(self.status, 0, wx.ALL, 8)
        sizer.Add(cancel_btn, 0, wx.ALL | wx.ALIGN_CENTER, 8)
        panel.SetSizer(sizer)
        sizer.Fit(self)
        self.Centre()

        self.open_btn.Bind(wx.EVT_BUTTON, self.on_open)
        cancel_btn.Bind(wx.EVT_BUTTON, self.on_cancel)
        self.Bind(wx.EVT_CLOSE, self.on_close)
        self.Bind(wx.EVT_CHAR_HOOK, self.on_char_hook)
        self.code_field.SetFocus()

        self.start_device_auth()

    def start_device_auth(self):
        """Запустить блокирующий Device Flow в отдельном потоке."""
        self.cancel_event = threading.Event()
        event = self.cancel_event
        self.status.SetLabel("Получаю код...")

        def worker():
            try:
                result = ymclient.device_login(
                    on_code=lambda code: wx.CallAfter(self.show_code, code),
                    should_cancel=event.is_set,
                )
            except Exception as exc:
                if not event.is_set():
                    wx.CallAfter(self.auth_failed, exc)
            else:
                if not event.is_set():
                    wx.CallAfter(self.auth_done, result)

        threading.Thread(target=worker, daemon=True, name="device-auth").start()

    def show_code(self, code):
        self.verification_url = code.verification_url or ""
        self.code_field.set_code(code.user_code or "")
        self.open_btn.Enable(True)
        self.status.SetLabel("Код готов, жду подтверждения входа на странице Яндекса")
        self.code_field.SetFocus()

    def auth_done(self, result):
        self.token = result.access_token
        self.refresh_token = getattr(result, "refresh_token", None)
        self.expires_in = getattr(result, "expires_in", None)
        self.EndModal(wx.ID_OK)

    def auth_failed(self, exc):
        self.status.SetLabel("Войти не получилось: %s. F5 — новый код" % exc)
        self.code_field.SetFocus()

    def on_open(self, event):
        if self.verification_url:
            webbrowser.open(self.verification_url)
            self.status.SetLabel("Страница входа открыта, введите код")
            self.code_field.SetFocus()

    def on_char_hook(self, event):
        if event.GetKeyCode() == wx.WXK_F5:
            self.on_retry()
            return
        event.Skip()

    def on_retry(self):
        self.cancel_event.set()
        self.code_field.set_code("")
        self.verification_url = ""
        self.open_btn.Enable(False)
        self.start_device_auth()
        self.code_field.SetFocus()

    def on_cancel(self, event):
        self.cancel_event.set()
        self.EndModal(wx.ID_CANCEL)

    def on_close(self, event):
        self.cancel_event.set()
        event.Skip()


class BrowserLoginDialog(wx.Dialog):
    """Дополнительный вход через браузер с вставкой адреса."""

    def __init__(self, parent):
        wx.Dialog.__init__(self, parent, title="Вход в Яндекс через браузер")
        self.token = None
        self.refresh_token = None
        self.expires_in = None

        panel = wx.Panel(self)
        info = wx.StaticText(
            panel,
            label=(
                "1. Нажмите кнопку Войти через браузер и войдите в аккаунт.\n"
                "2. После входа скопируйте адрес страницы целиком.\n"
                "3. Вставьте его в поле ниже и нажмите Enter."
            ),
        )
        self.open_btn = wx.Button(panel, label="&Войти через браузер")
        url_label = wx.StaticText(panel, label="А&дрес страницы после входа:")
        self.url_field = SingleLineTextCtrl(panel, size=(420, -1), style=wx.TE_PROCESS_ENTER)
        self.url_field.SetName("Адрес страницы после входа")
        self.status = wx.StaticText(panel, label="")
        self.status.SetName("Состояние входа")
        self.ok_btn = wx.Button(panel, wx.ID_OK)
        self.ok_btn.SetDefault()
        self.SetDefaultItem(self.ok_btn)
        self.SetAffirmativeId(wx.ID_OK)
        cancel_btn = wx.Button(panel, wx.ID_CANCEL)
        self.SetEscapeId(wx.ID_CANCEL)

        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.Add(self.ok_btn, 0, wx.ALL, 4)
        buttons.Add(cancel_btn, 0, wx.ALL, 4)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(info, 0, wx.ALL, 8)
        sizer.Add(self.open_btn, 0, wx.ALL, 8)
        sizer.Add(url_label, 0, wx.LEFT | wx.TOP, 8)
        sizer.Add(self.url_field, 0, wx.ALL | wx.EXPAND, 8)
        sizer.Add(self.status, 0, wx.ALL, 8)
        sizer.Add(buttons, 0, wx.ALIGN_CENTER)
        panel.SetSizer(sizer)
        sizer.Fit(self)
        self.Centre()

        self.open_btn.Bind(wx.EVT_BUTTON, self.on_open)
        self.ok_btn.Bind(wx.EVT_BUTTON, self.on_ok)
        self.url_field.Bind(wx.EVT_TEXT_ENTER, self.on_ok)
        self.url_field.SetFocus()

    def on_open(self, event):
        webbrowser.open(ymclient.AUTH_URL)
        self.status.SetLabel("Страница входа открыта в браузере")
        self.url_field.SetFocus()

    def on_ok(self, event):
        token = ymclient.extract_token(self.url_field.GetValue())
        if not token:
            self.status.SetLabel("В этой строке нет токена, вставьте адрес целиком")
            self.url_field.SetFocus()
            return
        self.status.SetLabel("Проверяю токен...")
        self.ok_btn.Enable(False)

        def check():
            ymclient.YM(token)
            return token

        def ok(value):
            self.token = value
            self.EndModal(wx.ID_OK)

        def err(exc):
            self.ok_btn.Enable(True)
            self.status.SetLabel("Токен не подошёл: %s" % exc)
            self.url_field.SetFocus()

        run_bg(check, ok, err, name="проверка токена")


def ask_login(parent):
    """Спросить способ входа и вернуть токены выбранного способа."""
    chooser = AuthChoiceDialog(parent)
    chooser_result = chooser.ShowModal()
    choice = chooser.choice
    chooser.Destroy()
    if chooser_result != wx.ID_OK or not choice:
        return None, None, None

    dlg = BrowserLoginDialog(parent) if choice == "browser" else LoginDialog(parent)
    result = dlg.ShowModal()
    token = dlg.token
    refresh_token = dlg.refresh_token
    expires_in = dlg.expires_in
    dlg.Destroy()
    if result != wx.ID_OK or not token:
        return None, None, None
    return token, refresh_token, expires_in


def store_tokens(token, refresh_token, expires_in):
    """Сохранить токен; без refresh убрать старый файл обновления."""
    config.write_token(token)
    if refresh_token:
        config.write_refresh(refresh_token, expires_in)
        return
    try:
        os.remove(config.REFRESH_PATH)
    except Exception:
        pass


def build_track_info_text(track, meta, liked, path):
    """Собрать текст окна сведений: только то, что реально известно."""
    artists, title = ymclient.track_title(track)
    meta = meta or {}
    lines = []
    add = lines.append
    add("Исполнители: %s" % (", ".join(meta.get("artists") or []) or artists))
    name = ymclient.with_version(meta.get("title") or title, meta.get("version"))
    add("Название: %s" % name)
    album_label = meta.get("album_type") or "Альбом"
    add("%s: %s" % (album_label, meta.get("album") or "неизвестен"))
    if meta.get("album_artists"):
        add("Исполнители альбома: %s" % ", ".join(meta["album_artists"]))
    add("Год: %s" % (meta.get("year") or "неизвестен"))
    add("Жанр: %s" % (meta.get("genre") or "неизвестен"))
    if meta.get("labels"):
        add("Лейбл: %s" % ", ".join(str(label) for label in meta["labels"]))
    number = meta.get("track_number")
    if number:
        total = meta.get("track_total")
        add("Номер в альбоме: %s%s" % (number, " из %s" % total if total else ""))
    disc = meta.get("disc_number")
    if disc:
        disc_total = meta.get("disc_total")
        add("Диск: %s%s" % (disc, " из %s" % disc_total if disc_total else ""))
    duration = meta.get("duration_ms") or getattr(track, "duration_ms", 0)
    add("Длительность: %s" % ymclient.format_duration(duration))
    variants = meta.get("variants") or []
    if variants:
        add("Доступные форматы: %s" % ", ".join(variants))
    elif meta.get("variants_error"):
        add("Форматы не получены: %s" % meta["variants_error"])
    else:
        add("Доступные форматы: неизвестны")
    add("Идентификатор трека: %s" % (meta.get("track_id") or getattr(track, "id", "")))
    if meta.get("album_id"):
        add("Идентификатор альбома: %s" % meta["album_id"])
    add("Пометка explicit: %s" % ("да" if meta.get("explicit") else "нет"))
    add("В Мне нравится: %s" % ("да" if liked else "нет"))
    add("Файл: %s" % (path or "не скачан"))
    if meta.get("error"):
        add("Ошибка получения сведений: %s" % meta["error"])
    return "\n".join(lines)


class TrackInfoDialog(wx.Dialog):
    """Сведения о треке в поле только для чтения: читать и копировать."""

    def __init__(self, parent, text):
        wx.Dialog.__init__(self, parent, title="Сведения о треке")
        self.value = text
        panel = wx.Panel(self)
        self.text = wx.TextCtrl(
            panel,
            value=text,
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_DONTWRAP,
        )
        self.text.SetName("Сведения о треке")
        copy_btn = wx.Button(panel, wx.ID_ANY, label="&Копировать всё")
        close_btn = wx.Button(panel, wx.ID_CLOSE)
        close_btn.SetDefault()
        self.SetDefaultItem(close_btn)
        self.SetEscapeId(wx.ID_CLOSE)
        self._close_btn = close_btn

        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.Add(copy_btn, 0, wx.ALL, 4)
        buttons.Add(close_btn, 0, wx.ALL, 4)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(self.text, 1, wx.ALL | wx.EXPAND, 8)
        sizer.Add(buttons, 0, wx.ALIGN_CENTER)
        panel.SetSizer(sizer)
        self.SetSize((700, 460))
        self.Centre()

        copy_btn.Bind(wx.EVT_BUTTON, self.on_copy)
        close_btn.Bind(wx.EVT_BUTTON, lambda e: self.EndModal(wx.ID_CANCEL))
        self.Bind(wx.EVT_CHAR_HOOK, self.on_char_hook)
        self.text.SetFocus()
        self.text.SetInsertionPoint(0)

    def on_copy(self, event=None):
        if wx.TheClipboard.Open():
            wx.TheClipboard.SetData(wx.TextDataObject(self.value))
            wx.TheClipboard.Close()
            self.text.SetFocus()

    def on_char_hook(self, event):
        code = event.GetKeyCode()
        if code == wx.WXK_ESCAPE:
            self.EndModal(wx.ID_CANCEL)
            return
        if (
            code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER)
            and not event.ControlDown()
            and not event.AltDown()
            and not event.ShiftDown()
            and wx.Window.FindFocus() in (self.text, self._close_btn)
        ):
            self.EndModal(wx.ID_CANCEL)
            return
        event.Skip()


class LyricsDialog(wx.Dialog):
    """Текст песни в многострочном поле только для чтения."""

    def __init__(self, parent, title, text):
        wx.Dialog.__init__(self, parent, title="Текст песни — %s" % title)
        self.value = text
        panel = wx.Panel(self)
        self.text = wx.TextCtrl(
            panel,
            value=text,
            style=wx.TE_MULTILINE | wx.TE_READONLY,
        )
        self.text.SetName("Текст песни")
        copy_btn = wx.Button(panel, wx.ID_ANY, label="&Копировать всё")
        close_btn = wx.Button(panel, wx.ID_CLOSE)
        close_btn.SetDefault()
        self.SetDefaultItem(close_btn)
        self.SetEscapeId(wx.ID_CLOSE)
        self._close_btn = close_btn

        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.Add(copy_btn, 0, wx.ALL, 4)
        buttons.Add(close_btn, 0, wx.ALL, 4)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(self.text, 1, wx.ALL | wx.EXPAND, 8)
        sizer.Add(buttons, 0, wx.ALIGN_CENTER)
        panel.SetSizer(sizer)
        self.SetSize((640, 480))
        self.Centre()

        copy_btn.Bind(wx.EVT_BUTTON, self.on_copy)
        close_btn.Bind(wx.EVT_BUTTON, lambda e: self.EndModal(wx.ID_CANCEL))
        self.Bind(wx.EVT_CHAR_HOOK, self.on_char_hook)
        self.text.SetFocus()
        self.text.SetInsertionPoint(0)

    def on_copy(self, event=None):
        if wx.TheClipboard.Open():
            wx.TheClipboard.SetData(wx.TextDataObject(self.value))
            wx.TheClipboard.Close()
            self.text.SetFocus()

    def on_char_hook(self, event):
        code = event.GetKeyCode()
        if code == wx.WXK_ESCAPE:
            self.EndModal(wx.ID_CANCEL)
            return
        if (
            code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER)
            and not event.ControlDown()
            and not event.AltDown()
            and not event.ShiftDown()
            and wx.Window.FindFocus() in (self.text, self._close_btn)
        ):
            self.EndModal(wx.ID_CANCEL)
            return
        event.Skip()


class NewPlaylistDialog(wx.Dialog):
    """Создание нового плейлиста."""

    def __init__(self, parent):
        wx.Dialog.__init__(self, parent, title="Новый плейлист")
        panel = wx.Panel(self)
        label = wx.StaticText(panel, label="&Название плейлиста:")
        self.title_field = SingleLineTextCtrl(panel, size=(340, -1), style=wx.TE_PROCESS_ENTER)
        self.title_field.SetName("Название плейлиста")
        ok_btn = wx.Button(panel, wx.ID_OK)
        ok_btn.SetDefault()
        self.SetDefaultItem(ok_btn)
        self.SetAffirmativeId(wx.ID_OK)
        cancel_btn = wx.Button(panel, wx.ID_CANCEL)
        self.SetEscapeId(wx.ID_CANCEL)

        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.Add(ok_btn, 0, wx.ALL, 4)
        buttons.Add(cancel_btn, 0, wx.ALL, 4)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(label, 0, wx.LEFT | wx.TOP, 8)
        sizer.Add(self.title_field, 0, wx.ALL | wx.EXPAND, 8)
        sizer.Add(buttons, 0, wx.ALIGN_CENTER)
        panel.SetSizer(sizer)
        sizer.Fit(self)
        self.Centre()

        self.title_field.Bind(wx.EVT_TEXT_ENTER, lambda e: self.EndModal(wx.ID_OK))
        self.title_field.SetFocus()

    def playlist_title(self):
        return self.title_field.GetValue().strip()


class NotificationDialog(wx.Dialog):
    """Немодальное окно уведомления, выходящее на передний план."""

    def __init__(self, parent, text, owner_frame=None, prev_focus=None):
        wx.Dialog.__init__(
            self,
            parent,
            title=APP_NAME,
            style=wx.DEFAULT_DIALOG_STYLE | wx.STAY_ON_TOP,
        )
        self._owner_frame = owner_frame
        self._prev_focus = prev_focus
        self._closed = False
        panel = wx.Panel(self)
        self.message = wx.StaticText(panel, label=text)
        self.message.SetName(text)
        self.ok_btn = wx.Button(panel, wx.ID_OK)
        self.ok_btn.SetDefault()
        self.SetDefaultItem(self.ok_btn)
        self.SetAffirmativeId(wx.ID_OK)
        self.SetEscapeId(wx.ID_OK)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(self.message, 0, wx.ALL, 12)
        sizer.Add(self.ok_btn, 0, wx.ALL | wx.ALIGN_CENTER, 8)
        panel.SetSizer(sizer)
        sizer.Fit(self)
        self.Centre()

        self.ok_btn.Bind(wx.EVT_BUTTON, self.on_close)
        self.Bind(wx.EVT_CLOSE, self.on_close)
        self.Bind(wx.EVT_CHAR_HOOK, self.on_char_hook)

    def popup(self):
        self.Show()
        force_foreground_window(self)
        self.ok_btn.SetFocus()

    def on_char_hook(self, event):
        if event.GetKeyCode() in (wx.WXK_ESCAPE, wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self.on_close()
            return
        event.Skip()

    def on_close(self, event=None):
        if self._closed:
            return
        self._closed = True
        owner = self._owner_frame
        prev = self._prev_focus
        if owner is not None and getattr(owner, "_notify_dialog", None) is self:
            owner._notify_dialog = None
        try:
            self.Destroy()
        except Exception:
            pass
        if prev is not None:
            try:
                if prev and prev.IsShownOnScreen():
                    prev.SetFocus()
            except Exception:
                pass


class TrayIcon(wx.adv.TaskBarIcon):
    """Значок в области уведомлений: управление, когда окно свёрнуто."""

    def __init__(self, frame):
        wx.adv.TaskBarIcon.__init__(self)
        self.frame = frame
        self.update_icon(APP_NAME)
        self.Bind(wx.adv.EVT_TASKBAR_LEFT_DCLICK, self.on_dclick)

    def _icon(self):
        for art in (wx.ART_CDROM, wx.ART_INFORMATION):
            try:
                bitmap = wx.ArtProvider.GetBitmap(art, wx.ART_OTHER, (16, 16))
                icon = wx.Icon()
                icon.CopyFromBitmap(bitmap)
                return icon
            except Exception:
                log.debug("Значок %s не подошёл:\n%s", art, traceback.format_exc())
        return None

    def update_icon(self, tooltip):
        icon = self._icon()
        if icon is None:
            return
        try:
            self.SetIcon(icon, (tooltip or APP_NAME)[:120])
        except Exception:
            log.debug(
                "Подсказку трея обновить не удалось:\n%s", traceback.format_exc()
            )

    def on_dclick(self, event=None):
        self.frame.restore_from_tray()

    def CreatePopupMenu(self):
        menu = wx.Menu()
        show_item = menu.Append(wx.ID_ANY, "Развернуть")
        play_item = menu.Append(wx.ID_ANY, "Играть или пауза")
        next_item = menu.Append(wx.ID_ANY, "Следующий")
        prev_item = menu.Append(wx.ID_ANY, "Предыдущий")
        menu.AppendSeparator()
        exit_item = menu.Append(wx.ID_ANY, "Выход")
        self.Bind(wx.EVT_MENU, lambda e: self.frame.restore_from_tray(), show_item)
        self.Bind(wx.EVT_MENU, lambda e: self.frame.on_media_play(), play_item)
        self.Bind(wx.EVT_MENU, lambda e: self.frame.on_media_next(), next_item)
        self.Bind(wx.EVT_MENU, lambda e: self.frame.on_media_prev(), prev_item)
        self.Bind(wx.EVT_MENU, lambda e: self.frame.on_exit(), exit_item)
        return menu


class SettingsDialog(wx.Dialog):
    """Настройки программы: качество, журнал, трей и пауза между загрузками."""

    def __init__(self, parent, settings):
        wx.Dialog.__init__(self, parent, title="Настройки")
        self.settings = settings
        self.level = debug.current_level()

        panel = wx.Panel(self)
        quality_titles = [title for _key, title, _q, _c in ymclient.QUALITIES]
        play_label = wx.StaticText(panel, label="&Качество воспроизведения:")
        self.play_choice = wx.Choice(panel, choices=quality_titles)
        self.play_choice.SetName("Качество воспроизведения")
        download_label = wx.StaticText(panel, label="Качество ска&чивания:")
        self.download_choice = wx.Choice(panel, choices=quality_titles)
        self.download_choice.SetName("Качество скачивания")
        for choice, name in (
            (self.play_choice, "play_quality"),
            (self.download_choice, "download_quality"),
        ):
            key = settings.get(name) or ymclient.DEFAULT_QUALITY
            if key not in ymclient.QUALITY_KEYS:
                key = ymclient.DEFAULT_QUALITY
            choice.SetSelection(ymclient.QUALITY_KEYS.index(key))
        label = wx.StaticText(panel, label="&Журналирование:")
        self.keys = [key for key, _title in debug.LEVEL_TITLES]
        titles = [title for _key, title in debug.LEVEL_TITLES]
        self.choice = wx.Choice(panel, choices=titles)
        self.choice.SetName("Журналирование")
        try:
            self.choice.SetSelection(self.keys.index(self.level))
        except ValueError:
            self.choice.SetSelection(0)
        info = wx.StaticText(
            panel,
            label=(
                "Обычный: в файл пишутся только важные события,\n"
                "подробности попадают в журнал сами при ошибке.\n"
                "Подробный и Полный нужны для разбора конкретного сбоя."
            ),
        )
        self.tray_box = wx.CheckBox(
            panel, label="&Сворачивать в трей при закрытии окна"
        )
        self.tray_box.SetValue(bool(settings.get("tray_on_close", False)))
        notify_label = wx.StaticText(panel, label="&Уведомления:")
        self.notify_choice = wx.Choice(
            panel, choices=[title for _key, title in NOTIFICATION_MODES]
        )
        self.notify_choice.SetName("Уведомления")
        notify_mode = settings.get("notification_mode") or "tray"
        if notify_mode not in NOTIFICATION_MODE_KEYS:
            notify_mode = "tray"
        self.notify_choice.SetSelection(NOTIFICATION_MODE_KEYS.index(notify_mode))
        pause_label = wx.StaticText(
            panel, label="&Пауза между загрузками, миллисекунд:"
        )
        self.ai_box = wx.CheckBox(panel, label="&Меньше ИИ-контента")
        self.ai_box.SetName("Меньше ИИ-контента")
        self.ai_box.SetValue(bool(settings.get("less_ai_content", False)))
        self.pause_spin = wx.SpinCtrl(panel, min=0, max=10000)
        self.pause_spin.SetName("Пауза между загрузками, миллисекунд")
        try:
            self.pause_spin.SetValue(int(settings.get("download_pause_ms", 400)))
        except Exception:
            self.pause_spin.SetValue(400)
        ok_btn = wx.Button(panel, wx.ID_OK)
        ok_btn.SetDefault()
        self.SetDefaultItem(ok_btn)
        self.SetAffirmativeId(wx.ID_OK)
        cancel_btn = wx.Button(panel, wx.ID_CANCEL)
        self.SetEscapeId(wx.ID_CANCEL)

        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.Add(ok_btn, 0, wx.ALL, 4)
        buttons.Add(cancel_btn, 0, wx.ALL, 4)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(play_label, 0, wx.LEFT | wx.TOP, 8)
        sizer.Add(self.play_choice, 0, wx.ALL, 8)
        sizer.Add(download_label, 0, wx.LEFT | wx.TOP, 8)
        sizer.Add(self.download_choice, 0, wx.ALL, 8)
        sizer.Add(label, 0, wx.LEFT | wx.TOP, 8)
        sizer.Add(self.choice, 0, wx.ALL, 8)
        sizer.Add(info, 0, wx.ALL, 8)
        sizer.Add(self.tray_box, 0, wx.ALL, 8)
        sizer.Add(notify_label, 0, wx.LEFT | wx.TOP, 8)
        sizer.Add(self.notify_choice, 0, wx.ALL, 8)
        sizer.Add(self.ai_box, 0, wx.ALL, 8)
        sizer.Add(pause_label, 0, wx.LEFT | wx.TOP, 8)
        sizer.Add(self.pause_spin, 0, wx.ALL, 8)
        sizer.Add(buttons, 0, wx.ALIGN_CENTER)
        panel.SetSizer(sizer)
        sizer.Fit(self)
        self.Centre()
        self.play_choice.SetFocus()

    @staticmethod
    def _quality(choice):
        index = choice.GetSelection()
        if 0 <= index < len(ymclient.QUALITY_KEYS):
            return ymclient.QUALITY_KEYS[index]
        return ymclient.DEFAULT_QUALITY

    def chosen_play_quality(self):
        return self._quality(self.play_choice)

    def chosen_download_quality(self):
        return self._quality(self.download_choice)

    def chosen_level(self):
        index = self.choice.GetSelection()
        if 0 <= index < len(self.keys):
            return self.keys[index]
        return "normal"

    def chosen_tray(self):
        return bool(self.tray_box.GetValue())

    def chosen_notification_mode(self):
        index = self.notify_choice.GetSelection()
        if 0 <= index < len(NOTIFICATION_MODE_KEYS):
            return NOTIFICATION_MODE_KEYS[index]
        return "tray"

    def chosen_pause(self):
        return int(self.pause_spin.GetValue())

    def chosen_less_ai(self):
        return bool(self.ai_box.GetValue())


class QueueReportDialog(wx.Dialog):
    """Итог задания: сколько скачано и что не прошло."""

    RETRY = wx.ID_RETRY

    def __init__(self, parent, done, total, failures):
        wx.Dialog.__init__(self, parent, title="Итог загрузки")
        panel = wx.Panel(self)
        summary = wx.StaticText(
            panel,
            label="Скачано %d из %d. Не удалось: %d" % (done, total, len(failures)),
        )
        summary.SetName("Итог загрузки")
        groups = {}
        for _track, _title, reason in failures:
            groups[str(reason).split(":")[0]] = groups.get(
                str(reason).split(":")[0], 0
            ) + 1
        if groups:
            by_reason = wx.StaticText(
                panel,
                label="По причинам: "
                + ", ".join(
                    "%s — %d" % (name, count)
                    for name, count in sorted(
                        groups.items(), key=lambda item: -item[1]
                    )
                ),
            )
            by_reason.SetName("Причины пропуска")
        else:
            by_reason = None
        lines = [
            "%d. %s — %s" % (number, title, reason)
            for number, (_track, title, reason) in enumerate(failures, 1)
        ]
        self.value = "\n".join(lines)
        self.text = wx.TextCtrl(
            panel,
            value=self.value,
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_DONTWRAP,
        )
        self.text.SetName("Не скачанные треки и причины")
        copy_btn = wx.Button(panel, wx.ID_ANY, label="&Копировать список")
        retry_btn = wx.Button(panel, self.RETRY, label="&Повторить пропущенные")
        close_btn = wx.Button(panel, wx.ID_CLOSE)
        close_btn.SetDefault()
        self.SetDefaultItem(close_btn)
        self.SetEscapeId(wx.ID_CLOSE)
        self._close_btn = close_btn

        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.Add(copy_btn, 0, wx.ALL, 4)
        buttons.Add(retry_btn, 0, wx.ALL, 4)
        buttons.Add(close_btn, 0, wx.ALL, 4)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(summary, 0, wx.ALL, 8)
        if by_reason is not None:
            sizer.Add(by_reason, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        sizer.Add(self.text, 1, wx.ALL | wx.EXPAND, 8)
        sizer.Add(buttons, 0, wx.ALIGN_CENTER)
        panel.SetSizer(sizer)
        self.SetSize((700, 460))
        self.Centre()

        copy_btn.Bind(wx.EVT_BUTTON, self.on_copy)
        retry_btn.Bind(wx.EVT_BUTTON, self.on_retry)
        close_btn.Bind(wx.EVT_BUTTON, lambda e: self.EndModal(wx.ID_CANCEL))
        self.Bind(wx.EVT_CHAR_HOOK, self.on_char_hook)
        self.text.SetFocus()
        self.text.SetInsertionPoint(0)

    def on_copy(self, event=None):
        if wx.TheClipboard.Open():
            wx.TheClipboard.SetData(wx.TextDataObject(self.value))
            wx.TheClipboard.Close()
            self.text.SetFocus()

    def on_char_hook(self, event):
        code = event.GetKeyCode()
        if code == wx.WXK_ESCAPE:
            self.EndModal(wx.ID_CANCEL)
            return
        if (
            code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER)
            and not event.ControlDown()
            and not event.AltDown()
            and not event.ShiftDown()
            and wx.Window.FindFocus() in (self.text, self._close_btn)
        ):
            self.EndModal(wx.ID_CANCEL)
            return
        event.Skip()

    def on_retry(self, event):
        self.EndModal(self.RETRY)


class SingleFailDialog(wx.Dialog):
    """Один трек не скачался: короткое окно с причиной."""

    def __init__(self, parent, title, reason):
        wx.Dialog.__init__(self, parent, title="Трек не скачан")
        panel = wx.Panel(self)
        self.value = "Трек: %s\nПричина: %s" % (title, reason)
        self.text = wx.TextCtrl(
            panel,
            value=self.value,
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_DONTWRAP,
        )
        self.text.SetName("Трек не скачан")
        close_btn = wx.Button(panel, wx.ID_CLOSE)
        close_btn.SetDefault()
        self.SetDefaultItem(close_btn)
        self.SetEscapeId(wx.ID_CLOSE)
        self._close_btn = close_btn

        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.Add(close_btn, 0, wx.ALL, 4)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(self.text, 1, wx.ALL | wx.EXPAND, 8)
        sizer.Add(buttons, 0, wx.ALIGN_CENTER)
        panel.SetSizer(sizer)
        self.SetSize((560, 220))
        self.Centre()

        close_btn.Bind(wx.EVT_BUTTON, lambda e: self.EndModal(wx.ID_CANCEL))
        self.Bind(wx.EVT_CHAR_HOOK, self.on_char_hook)
        self.text.SetFocus()
        self.text.SetInsertionPoint(0)

    def on_char_hook(self, event):
        code = event.GetKeyCode()
        if code == wx.WXK_ESCAPE:
            self.EndModal(wx.ID_CANCEL)
            return
        if (
            code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER)
            and not event.ControlDown()
            and not event.AltDown()
            and not event.ShiftDown()
            and wx.Window.FindFocus() in (self.text, self._close_btn)
        ):
            self.EndModal(wx.ID_CANCEL)
            return
        event.Skip()


class MainFrame(wx.Frame):
    def __init__(self, ym, settings):
        wx.Frame.__init__(self, None, title=APP_TITLE, size=(760, 520))
        account = getattr(ym, "account_name", "") or ""
        if account:
            self.SetTitle("%s (%s)" % (APP_TITLE, account))
        self.ym = ym
        self.settings = settings
        self.tracks = []
        self.liked_tracks = []
        self._liked_loaded = False
        self._tracks_loaded = False
        self.current_index = -1
        self.current_track = None
        self.player = None
        self._play_request_id = 0
        # «Моя волна»: лента приходит порциями, метка нужна для отклика.
        self._wave_batch = None
        self._wave_session = None
        self._wave_radio_sent = False
        self._wave_queue = []
        self._wave_loaded = False
        self._wave_loading = False
        self._wave_needing = False
        self._wave_secs = []
        self._wave_started_at = None
        self._wave_reported = None
        self._wave_track = None
        self._play_session = None
        self._content_request_id = 0
        self._content_cancel_event = None
        self._search_query = ""
        self._search_page = -1
        self._search_total = 0
        self._search_loading = False
        self._search_finished = False
        self._search_ids = set()
        # Вид поиска и возврат к выдаче из открытого альбома, книги и т. п.
        kind = self.settings.get("search_kind") or "all"
        self._search_kind = kind if kind in ymclient.SEARCH_KIND_KEYS else "all"
        self._search_mixed = False
        self._search_plain = False
        self._search_stack = []
        self._stream_cache = {}
        self._last_mouse_click = 0.0
        self._last_mouse_index = -1
        self._filter_timer = None
        self.all_tracks = []
        self._download_queue = []
        self._download_active = False
        self._download_ids = set()
        self._download_done = 0
        self._download_total = 0
        self._download_errors = []
        self._download_other = 0
        self._marked = []
        self._focus_after_search = False
        # Трек запущен сам, по ходу очереди, а не нажатием: отказ по нему
        # не останавливает очередь, программа идёт к следующему.
        self._auto_advance = False
        self._auto_skips = 0
        # Трек, на который встать, когда раздел догрузится: (раздел, трек).
        self._pending_select = None
        # Строка состояния открытой страницы, чтобы повторить её при возврате.
        self._page_status = None
        self._focus_after_load = False
        self._section_cache = {}
        self._last_section = SEC_LIKED
        self._relogin_open = False
        self._repeat = bool(self.settings.get("repeat", False))
        mode = self.settings.get("shuffle_mode")
        if mode not in (MODE_OFF, MODE_SHUFFLE, MODE_RANDOM):
            mode = MODE_SHUFFLE if self.settings.get("shuffle") else MODE_OFF
        self.settings.pop("shuffle", None)
        self.settings["shuffle_mode"] = mode
        self._mode = mode
        self._shuffle = mode != MODE_OFF
        self._shuffle_order = []
        # Разделы, в которых случайный ход по своей ленте не путает сама волна.
        self._shuffle_auto = {
            SEC_LIKED: True,
            SEC_SEARCH: True,
            SEC_CHART: True,
            SEC_RECOMMEND: True,
            SEC_WAVE: False,
            SEC_DISLIKES: True,
        }
        self._liked_track_ids = set()
        self._liked_album_ids = set()
        self._liked_artist_ids = set()
        self._liked_playlist_ids = set()
        self._disliked_track_ids = set()
        self._disliked_artist_ids = set()
        self._likes_state_loaded = False
        self._removed_likes = []
        self._own_playlists = []
        self._notify_dialog = None
        self._current_page_item = None
        self._view_kind = "liked_root"
        self._download_started_at = 0.0
        self._download_last_event = 0.0
        self._download_stage = ""
        self._download_paused = False
        self._download_waiting = False
        self._download_pause_ms = int(self.settings.get("download_pause_ms", 400))
        self._last_token_check = 0
        self._debug_timer = None
        self._failed_tracks = []
        self._log_dialog_open = False
        self._tray = None
        self._force_exit = False

        debug.set_flush_callback(self._on_log_flush)
        log.info("Создаю главное окно, аккаунт: %s", account or "без имени")
        log.debug("Настройки: %r", settings)
        self._build_menu()
        self._build_ui()
        self._start_player()
        self._debug_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.on_debug_timer, self._debug_timer)
        self._debug_timer.Start(10000)
        self.Bind(wx.EVT_CLOSE, self.on_close)
        self.Bind(wx.EVT_ICONIZE, self.on_iconize)
        self.Centre()
        self._update_list_visibility()
        self.Show()
        wx.CallAfter(self._focus_track_list)
        self._register_media_keys()
        self.section.SetSelection(SEC_LIKED)
        self._last_section = SEC_LIKED
        self.settings["section"] = SEC_LIKED
        self._load_initial_account_state()
        self.show_liked_root(focus=True)

    # ── интерфейс ──
    def _build_menu(self):
        bar = wx.MenuBar()

        app_menu = wx.Menu()
        self.mi_logout = app_menu.Append(wx.ID_ANY, "Сменить аккаунт")
        self.mi_folder = app_menu.Append(wx.ID_ANY, "Папка для скачивания")
        self.mi_settings = app_menu.Append(wx.ID_ANY, "Настройки\tF8")
        self.mi_tray = app_menu.Append(wx.ID_ANY, "Свернуть в трей\tShift+Escape")
        app_menu.AppendSeparator()
        self.mi_exit = app_menu.Append(wx.ID_EXIT, "Выход")
        bar.Append(app_menu, "&Приложение")

        play_menu = wx.Menu()
        self.mi_play = play_menu.Append(wx.ID_ANY, "Воспроизвести (Enter)")
        self.mi_pause = play_menu.Append(wx.ID_ANY, "Пауза и продолжение (Escape)")
        self.mi_restart = play_menu.Append(wx.ID_ANY, "Играть сначала (Ctrl+X)")
        play_menu.AppendSeparator()
        self.mi_next = play_menu.Append(
            wx.ID_ANY, "Следующий трек (Shift+Стрелка вправо)"
        )
        self.mi_prev = play_menu.Append(
            wx.ID_ANY, "Предыдущий трек (Shift+Стрелка влево)"
        )
        play_menu.AppendSeparator()
        self.mi_seek_back = play_menu.Append(
            wx.ID_ANY, "Перемотка назад (Ctrl+Стрелка влево)"
        )
        self.mi_seek_fwd = play_menu.Append(
            wx.ID_ANY, "Перемотка вперёд (Ctrl+Стрелка вправо)"
        )
        self.mi_vol_up = play_menu.Append(wx.ID_ANY, "Громче (Ctrl+Стрелка вверх)")
        self.mi_vol_down = play_menu.Append(wx.ID_ANY, "Тише (Ctrl+Стрелка вниз)")
        bar.Append(play_menu, "&Воспроизведение")

        content = wx.Menu()
        self.mi_refresh = content.Append(wx.ID_ANY, "Обновить\tF5")
        content.AppendSeparator()
        self.mi_download = content.Append(wx.ID_ANY, "Скачать трек\tCtrl+Space")
        self.mi_download_marked = content.Append(wx.ID_ANY, "Скачать выбранные")
        self.mi_resume = content.Append(wx.ID_ANY, "Возобновить загрузку")
        self.mi_resume.Enable(False)
        self.mi_retry = content.Append(wx.ID_ANY, "Повторить пропущенные")
        self.mi_retry.Enable(False)
        self.mi_create_playlist = content.Append(
            wx.ID_ANY, "Создать плейлист...\tCtrl+N"
        )
        self.mi_rename_playlist = content.Append(wx.ID_ANY, "Переименовать плейлист")
        self.mi_delete_playlist = content.Append(wx.ID_ANY, "Удалить плейлист")
        self.mi_remove_from_playlist = content.Append(
            wx.ID_ANY, "Удалить из плейлиста"
        )
        self.mi_upload_ugc = content.Append(
            wx.ID_ANY, "Загрузить свои треки в плейлист..."
        )
        content.AppendSeparator()
        self.mi_mark = content.Append(
            wx.ID_ANY, "Отметить трек или снять отметку (Пробел)"
        )
        self.mi_mark_all = content.Append(
            wx.ID_ANY, "Отметить все треки списка (Shift+Пробел)"
        )
        self.mi_unmark = content.Append(
            wx.ID_ANY, "Убрать трек из отмеченных (Delete в списке выбранных)"
        )
        content.AppendSeparator()
        self.mi_like = content.Append(
            wx.ID_ANY, "Добавить в Мне нравится (Shift+Enter)"
        )
        self.mi_unlike = content.Append(
            wx.ID_ANY, "Убрать из Мне нравится (Delete)"
        )
        self.mi_undo_like = content.Append(
            wx.ID_ANY, "Вернуть снятый лайк (Ctrl+Z)"
        )
        content.AppendSeparator()
        self.mi_lyrics = content.Append(wx.ID_ANY, "Текст песни\tCtrl+L")
        self.mi_info = content.Append(wx.ID_ANY, "Сведения о треке\tAlt+Enter")
        self.mi_focus_search = content.Append(
            wx.ID_ANY, "Перейти в поле поиска (Ctrl+F)"
        )
        content.AppendSeparator()
        self.mi_repeat = content.AppendCheckItem(wx.ID_ANY, "Повтор трека\tCtrl+Alt+R")
        self.mi_shuffle = content.AppendCheckItem(
            wx.ID_ANY, "Режим перемешивания\tCtrl+Alt+S"
        )
        self.mi_random = content.AppendCheckItem(
            wx.ID_ANY, "Режим случайный трек\tCtrl+Alt+W"
        )
        self.mi_repeat.Check(self._repeat)
        self.mi_shuffle.Check(self._mode == MODE_SHUFFLE)
        self.mi_random.Check(self._mode == MODE_RANDOM)
        bar.Append(content, "&Контент")

        help_menu = wx.Menu()
        self.mi_keys = help_menu.Append(wx.ID_ANY, "Горячие клавиши\tCtrl+F1")
        self.mi_log = help_menu.Append(wx.ID_ANY, "Открыть папку с журналом отладки")
        self.mi_state = help_menu.Append(wx.ID_ANY, "Записать снимок состояния в журнал")
        self.mi_about = help_menu.Append(wx.ID_ABOUT, "О программе\tF1")
        bar.Append(help_menu, "&Справка")

        self.SetMenuBar(bar)
        self.Bind(wx.EVT_MENU, self.on_logout, self.mi_logout)
        self.Bind(wx.EVT_MENU, self.on_choose_folder, self.mi_folder)
        self.Bind(wx.EVT_MENU, self.on_exit, self.mi_exit)
        self.Bind(wx.EVT_MENU, self.on_refresh, self.mi_refresh)
        self.Bind(wx.EVT_MENU, self.on_download, self.mi_download)
        self.Bind(wx.EVT_MENU, self.on_download_marked, self.mi_download_marked)
        self.Bind(wx.EVT_MENU, self.on_resume_download, self.mi_resume)
        self.Bind(wx.EVT_MENU, self.on_retry_failed, self.mi_retry)
        self.Bind(wx.EVT_MENU, self.on_create_playlist, self.mi_create_playlist)
        self.Bind(wx.EVT_MENU, self.on_rename_playlist, self.mi_rename_playlist)
        self.Bind(wx.EVT_MENU, self.on_delete_playlist, self.mi_delete_playlist)
        self.Bind(
            wx.EVT_MENU, self.on_remove_from_playlist, self.mi_remove_from_playlist
        )
        self.Bind(wx.EVT_MENU, self.on_upload_ugc, self.mi_upload_ugc)
        self.Bind(wx.EVT_MENU, self.on_settings, self.mi_settings)
        self.Bind(wx.EVT_MENU, lambda e: self.minimize_to_tray(), self.mi_tray)
        self.Bind(wx.EVT_MENU, self.on_lyrics, self.mi_lyrics)
        self.Bind(wx.EVT_MENU, self.on_track_info, self.mi_info)
        self.Bind(wx.EVT_MENU, self.on_like, self.mi_like)
        self.Bind(wx.EVT_MENU, self.on_unlike, self.mi_unlike)
        self.Bind(wx.EVT_MENU, self.on_undo_like, self.mi_undo_like)
        self.Bind(wx.EVT_MENU_OPEN, self._on_menu_open)
        self.Bind(wx.EVT_MENU, self.on_toggle_repeat, self.mi_repeat)
        self.Bind(wx.EVT_MENU, self.on_toggle_shuffle, self.mi_shuffle)
        self.Bind(wx.EVT_MENU, self.on_toggle_random, self.mi_random)
        self.Bind(wx.EVT_MENU, self.on_keys, self.mi_keys)
        self.Bind(wx.EVT_MENU, self.on_open_log, self.mi_log)
        self.Bind(wx.EVT_MENU, self.on_dump_state, self.mi_state)
        self.Bind(wx.EVT_MENU, self.on_about, self.mi_about)
        self.Bind(wx.EVT_MENU, lambda e: self.play_selected(), self.mi_play)
        self.Bind(wx.EVT_MENU, self.on_menu_pause, self.mi_pause)
        self.Bind(wx.EVT_MENU, self.on_menu_restart, self.mi_restart)
        self.Bind(wx.EVT_MENU, self.on_menu_next, self.mi_next)
        self.Bind(wx.EVT_MENU, self.on_menu_prev, self.mi_prev)
        self.Bind(wx.EVT_MENU, lambda e: self.seek(-2), self.mi_seek_back)
        self.Bind(wx.EVT_MENU, lambda e: self.seek(2), self.mi_seek_fwd)
        self.Bind(wx.EVT_MENU, lambda e: self.change_volume(5), self.mi_vol_up)
        self.Bind(wx.EVT_MENU, lambda e: self.change_volume(-5), self.mi_vol_down)
        self.Bind(wx.EVT_MENU, self.on_menu_mark, self.mi_mark)
        self.Bind(wx.EVT_MENU, lambda e: self.mark_all_visible(), self.mi_mark_all)
        self.Bind(wx.EVT_MENU, self.on_menu_unmark, self.mi_unmark)
        self.Bind(wx.EVT_MENU, self.on_menu_focus_search, self.mi_focus_search)

    def _build_ui(self):
        panel = wx.Panel(self)
        self.content_panel = panel

        section_label = wx.StaticText(panel, label="&Раздел:")
        self.section = wx.Choice(panel, choices=SECTIONS)
        self.section.SetName("Раздел")
        self.section.SetSelection(0)

        self.global_search_label = wx.StaticText(panel, label="П&оиск:")
        self.search = SingleLineTextCtrl(panel, style=wx.TE_PROCESS_ENTER)
        self.search.SetName("Поиск в Яндекс Музыке")
        self.kind_label = wx.StaticText(panel, label="&Что искать:")
        self.kind_choice = wx.Choice(
            panel, choices=[title for _key, title in ymclient.SEARCH_KINDS]
        )
        self.kind_choice.SetName("Что искать")
        self.kind_choice.SetSelection(ymclient.SEARCH_KIND_KEYS.index(self._search_kind))
        self.search_btn = wx.Button(panel, label="&Искать")

        self.filter_label = wx.StaticText(panel, label="&Фильтр:")
        self.filter_field = SingleLineTextCtrl(panel, style=wx.TE_PROCESS_ENTER)
        self.filter_field.SetName("Поиск")
        self.filter_field.SetHint("Поиск")

        self.counter = wx.StaticText(panel, label="0 аудио")
        self.list = wx.ListBox(panel, style=wx.LB_SINGLE)
        self.list.SetName("Список")
        self.download_progress = wx.Gauge(panel, range=100)
        self.download_progress.SetName("Прогресс скачивания")
        self.download_progress.SetValue(0)
        self.download_progress.Hide()
        self.marked_label = wx.StaticText(panel, label="Выбрано 0 аудио")
        self.marked_list = wx.ListBox(panel, style=wx.LB_SINGLE)
        self.marked_list.SetName("Выбрано 0 аудио")
        self.marked_btn = wx.Button(panel, label="Скачать в&ыбранные")
        self.marked_label.Hide()
        self.marked_list.Hide()
        self.marked_btn.Hide()
        self.now = wx.StaticText(panel, label="Ничего не играет")

        # Устройство вывода звука — сразу под списком аудио, во всех разделах
        # (Андрей, 2026-09-21: «чтобы перед каждым разделом был список
        # комбинированный… после списка записей»).
        self.device_label = wx.StaticText(panel, label="&Устройство вывода:")
        self.device_choice = wx.Choice(panel, choices=["По умолчанию"])
        self.device_choice.SetName("Устройство вывода")
        self.device_choice.SetSelection(0)
        self.device_now = wx.StaticText(panel, label="Звук: По умолчанию")

        top = wx.BoxSizer(wx.HORIZONTAL)
        top.Add(section_label, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 4)
        top.Add(self.section, 0, wx.ALL, 4)
        top.Add(self.global_search_label, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 4)
        top.Add(self.search, 1, wx.ALL | wx.EXPAND, 4)
        top.Add(self.kind_label, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 4)
        top.Add(self.kind_choice, 0, wx.ALL, 4)
        top.Add(self.search_btn, 0, wx.ALL, 4)

        sizer = wx.BoxSizer(wx.VERTICAL)
        self.content_sizer = sizer
        self.filter_row = wx.BoxSizer(wx.HORIZONTAL)
        self.filter_row.Add(self.filter_label, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 4)
        self.filter_row.Add(self.filter_field, 1, wx.ALL | wx.EXPAND, 4)

        sizer.Add(top, 0, wx.EXPAND)
        sizer.Add(self.filter_row, 0, wx.EXPAND)
        sizer.Add(self.counter, 0, wx.ALL, 4)
        sizer.Add(self.list, 1, wx.ALL | wx.EXPAND, 4)
        sizer.Add(self.marked_label, 0, wx.ALL, 4)
        sizer.Add(self.marked_list, 0, wx.ALL | wx.EXPAND, 4)
        sizer.Add(self.marked_btn, 0, wx.ALL, 4)
        sizer.Add(self.download_progress, 0, wx.ALL | wx.EXPAND, 4)
        self.device_row = wx.BoxSizer(wx.HORIZONTAL)
        self.device_row.Add(
            self.device_label, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 4
        )
        self.device_row.Add(self.device_choice, 0, wx.ALL, 4)
        self.device_row.Add(
            self.device_now, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 4
        )
        sizer.Add(self.device_row, 0, wx.EXPAND)
        sizer.Add(self.now, 0, wx.ALL, 4)
        panel.SetSizer(sizer)

        self.status_bar = self.CreateStatusBar()
        self.status_bar.SetStatusText("Готово")

        self.section.Bind(wx.EVT_CHOICE, self.on_section)
        self.search.Bind(wx.EVT_TEXT_ENTER, self.on_search)
        self.search_btn.Bind(wx.EVT_BUTTON, self.on_search)
        self.kind_choice.Bind(wx.EVT_CHOICE, self.on_search_kind)
        self._filter_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.on_filter_timer, self._filter_timer)
        self.filter_field.Bind(wx.EVT_TEXT, self.on_filter_text)
        self.filter_field.Bind(wx.EVT_TEXT_ENTER, self.on_filter_now)
        self.filter_field.Bind(wx.EVT_KEY_DOWN, self.on_search_key)
        self.list.Bind(wx.EVT_KEY_DOWN, self.on_key)
        self.marked_list.Bind(wx.EVT_KEY_DOWN, self.on_marked_key)
        self.marked_btn.Bind(wx.EVT_BUTTON, self.on_download_marked)
        self.device_choice.Bind(wx.EVT_CHOICE, self.on_device_choice)
        self.device_choice.Bind(wx.EVT_KILL_FOCUS, self.on_device_leave)
        self.list.Bind(wx.EVT_LEFT_UP, self.on_list_click)
        self.list.Bind(wx.EVT_MOUSEWHEEL, self.on_list_wheel)
        self.list.Bind(wx.EVT_LEFT_DCLICK, self.on_list_dclick)
        self.list.Bind(wx.EVT_LISTBOX, self.on_list_selection)
        self.list.Bind(wx.EVT_CONTEXT_MENU, self.on_list_context_menu)
        self.Bind(wx.EVT_CHAR_HOOK, self.on_char_hook)
        self.Bind(wx.EVT_ACTIVATE, self.on_activate)
        self.search.Bind(wx.EVT_KEY_DOWN, self.on_search_key)

        accel = wx.AcceleratorTable([
            (wx.ACCEL_NORMAL, wx.WXK_F5, self.mi_refresh.GetId()),
            (wx.ACCEL_NORMAL, wx.WXK_F1, self.mi_about.GetId()),
            (wx.ACCEL_CTRL, wx.WXK_F1, self.mi_keys.GetId()),
            (wx.ACCEL_CTRL, ord("N"), self.mi_create_playlist.GetId()),
            (wx.ACCEL_CTRL, ord("L"), self.mi_lyrics.GetId()),
            (wx.ACCEL_CTRL | wx.ACCEL_ALT, ord("R"), self.mi_repeat.GetId()),
            (wx.ACCEL_CTRL | wx.ACCEL_ALT, ord("S"), self.mi_shuffle.GetId()),
            (wx.ACCEL_CTRL | wx.ACCEL_ALT, ord("W"), self.mi_random.GetId()),
        ])
        self.SetAcceleratorTable(accel)
        self._update_top_controls()

    def _load_initial_account_state(self):
        """При старте быстро получить номера лайков/дизлайков и список своих плейлистов."""
        def fetch():
            state = self.ym.liked_and_disliked_ids()
            try:
                own = self.ym.own_playlists()
            except Exception as exc:
                log.warning("Свои плейлисты при старте не получены: %s", exc)
                own = []
            try:
                account_settings = self.ym.account_settings()
            except Exception as exc:
                log.warning("Настройки аккаунта при старте не получены: %s", exc)
                account_settings = None
            return state, own, account_settings

        def ok(data):
            state, own, account_settings = data
            if isinstance(account_settings, dict):
                less_ai = account_settings.get("aiContentReductionEnabled")
                if isinstance(less_ai, bool):
                    self.settings["less_ai_content"] = less_ai
                    config.save(self.settings)
            self._liked_track_ids = set(state.get("tracks", ()))
            self._liked_album_ids = set(state.get("albums", ()))
            self._liked_artist_ids = set(state.get("artists", ()))
            self._liked_playlist_ids = set(state.get("playlists", ()))
            self._disliked_track_ids = set(state.get("disliked_tracks", ()))
            self._disliked_artist_ids = set(state.get("disliked_artists", ()))
            self._likes_state_loaded = True
            if own:
                self._own_playlists = list(own)

        run_bg(
            fetch,
            ok,
            lambda exc: log.warning("Начальная сводка лайков не получена: %s", exc),
            name="начальная сводка лайков",
        )

    def _section(self):
        """Номер текущего раздела."""
        return self.section.GetSelection()

    def _update_top_controls(self):
        """Поиск — только в разделе «Поиск», фильтр — везде, где загружено содержимое."""
        section = self._section()
        search_section = section == SEC_SEARCH
        self.global_search_label.Show(search_section)
        self.search.Show(search_section)
        self.search_btn.Show(search_section)
        self.kind_label.Show(search_section)
        self.kind_choice.Show(search_section)

        show_filter = self._tracks_loaded and not search_section
        self.filter_label.Show(show_filter)
        self.filter_field.Show(show_filter)
        self.content_panel.Layout()

    def _start_player(self):
        try:
            from app_modules import player as player_module

            self.player = player_module.Player(
                on_end=lambda: wx.CallAfter(self.on_track_end),
                volume=int(self.settings.get("volume", 70)),
                device=self.settings.get("audio_device") or "auto",
                on_devices=self.on_devices_changed,
            )
        except Exception as exc:
            log.critical("Плеер не запустился:\n%s", debug.exception_details(exc))
            self.player = None
            wx.MessageBox(
                "Не удалось запустить воспроизведение: %s" % exc,
                APP_NAME,
                wx.OK | wx.ICON_ERROR,
            )
        else:
            self._fill_devices(self.player.devices())

    # ── данные ──
    def _focus_track_list(self):
        """Сделать список активным и доступным для Enter сразу после загрузки."""
        if not hasattr(self, "list") or not self.list:
            return
        try:
            tracks = getattr(self, "tracks", ())
            if tracks and self.list.GetSelection() == wx.NOT_FOUND:
                self.list.SetSelection(0)
            # SetFocusFromKbd даёт Windows/NVDA именно клавиатурный фокус,
            # а SetFocus оставляет совместимость с версиями wxPython.
            set_focus_from_kbd = getattr(self.list, "SetFocusFromKbd", None)
            if set_focus_from_kbd:
                set_focus_from_kbd()
            self.list.SetFocus()
        except Exception:
            pass

    def _update_list_visibility(self):
        """Список виден всегда. Счётчик — только у настоящих аудио."""
        # Как в 2.0: список виден всегда, даже пустой,
        # чтобы фокус на списке был с первой секунды.
        changed = False
        if not self.list.IsShown():
            self.list.Show(True)
            changed = True
        show_counter = self._audio_count(self.tracks) is not None
        list_name = "Аудиосписок" if show_counter else "Список"
        if self.list.GetName() != list_name:
            self.list.SetName(list_name)
        if self.counter.IsShown() != show_counter:
            self.counter.Show(show_counter)
            changed = True
        if changed:
            self.content_panel.Layout()

    def _begin_content_request(self):
        """Отменить старую загрузку и получить номер новой."""
        if self._content_cancel_event:
            self._content_cancel_event.set()
        self._content_request_id += 1
        event = threading.Event()
        self._content_cancel_event = event
        return self._content_request_id, event

    def _clear_tracks(self, keep_stack=False):
        self.tracks = []
        self.all_tracks = []
        self._liked_loaded = False
        self._tracks_loaded = False
        if hasattr(self, "filter_field"):
            self.filter_field.ChangeValue("")
        self._search_query = ""
        self._search_page = -1
        self._search_total = 0
        self._search_loading = False
        self._search_finished = False
        self._search_ids = set()
        self._search_mixed = False
        self._search_plain = False
        if not keep_stack:
            self._search_stack = []
        self._current_page_item = None
        self._update_top_controls()
        self.list.Freeze()
        self.list.Clear()
        self.list.Thaw()
        self.counter.SetLabel(self._list_count_label())
        self._update_list_visibility()

    def _index_of(self, track):
        """Позиция трека в текущем списке по id, а не по объекту."""
        key = track_key(track)
        if key is None:
            return -1
        for index, item in enumerate(self.tracks):
            if track_key(item) == key:
                return index
        return -1

    def _current_position(self):
        """Где сейчас играющий трек, или выделение, если его нет."""
        index = self._index_of(self.current_track)
        if index >= 0:
            return index
        selected = self.list.GetSelection()
        return selected if selected != wx.NOT_FOUND else -1

    def _set_visible_tracks(self, tracks, focus=False):
        """Показать переданный список и сохранить выбранный трек, если возможно."""
        selected = self.list.GetSelection()
        selected_track = self.tracks[selected] if 0 <= selected < len(self.tracks) else None
        self.tracks = list(tracks)
        self.list.Freeze()
        self.list.Set([self._entry_line(t) for t in self.tracks])
        self.list.Thaw()
        self.counter.SetLabel(self._list_count_label())
        self._update_list_visibility()
        if self.tracks:
            new_selection = self._index_of(selected_track)
            self.list.SetSelection(new_selection if new_selection >= 0 else 0)
        else:
            self.list.SetSelection(wx.NOT_FOUND)
        if focus:
            wx.CallAfter(self._focus_track_list)

    def _is_audio_entry(self, entry):
        """Всё, что включается или скачивается: трек, выпуск подкаста, глава книги."""
        return not isinstance(entry, SearchItem)

    def _audio_count(self, items):
        """Сколько в списке можно включить или скачать. None — таких нет."""
        count = sum(1 for item in items if self._is_audio_entry(item))
        if not count:
            return None
        return count

    def _count_label(self, items):
        """Только «N аудио». Для категорий, стран и прочего пусто."""
        count = self._audio_count(items)
        if count is None:
            return ""
        return "%d аудио" % count

    def _list_count_label(self):
        return self._count_label(self.tracks)

    def _entry_line(self, entry):
        """Строка списка: трек, а в поиске ещё найденные альбомы, книги и т. п."""
        if isinstance(entry, SearchItem):
            prefix = entry.title() if (self._search_mixed or entry.label) else ""
            if prefix and prefix != "Трек":
                return "%s: %s" % (prefix, entry.line)
            return entry.line
        if self._search_plain:
            # Главы и выпуски: без длинного списка чтецов перед названием, но с версией.
            return "%s  %s" % (
                ymclient.full_title(entry, display_line(entry)),
                ymclient.format_duration(getattr(entry, "duration_ms", 0) or 0),
            )
        if self._search_mixed:
            kind = ymclient.track_kind(entry)
            prefix = ymclient.ENTRY_TITLES.get(kind, "")
            if prefix and prefix != "Трек":
                return "%s: %s" % (prefix, display_line(entry))
            return display_line(entry)
        return display_line(entry)

    def _track_indices(self):
        """Номера настоящих треков списка: найденные альбомы и прочее не играются."""
        return [i for i, item in enumerate(self.tracks) if not isinstance(item, SearchItem)]

    def _refresh_view(self, focus=False):
        """Показать загруженные треки текущего раздела с учётом фильтра."""
        visible = filter_tracks(self.all_tracks, self.filter_field.GetValue())
        self._set_visible_tracks(visible, focus=focus)

    def _append_tracks(self, tracks):
        """Добавить порцию лайкнутых треков в конец уже показанного списка."""
        batch = list(tracks)
        if not batch:
            return

        first_batch = not self.all_tracks
        self.all_tracks.extend(batch)
        if self._view_kind == "liked_tracks":
            self.liked_tracks = self.all_tracks
            for item in batch:
                key = track_key(item)
                if key:
                    self._liked_track_ids.add(key)
        elif self._view_kind == "disliked_tracks":
            for item in batch:
                key = track_key(item)
                if key:
                    self._disliked_track_ids.add(key)
        query = self.filter_field.GetValue() if hasattr(self, "filter_field") else ""
        visible_batch = filter_tracks(batch, query)
        if not visible_batch:
            return

        self.list.Freeze()
        self.list.Append([display_line(track) for track in visible_batch])
        self.list.Thaw()
        self.tracks.extend(visible_batch)
        self.counter.SetLabel(self._list_count_label())
        self._update_list_visibility()

        if self._pending_select is not None:
            # Вернулись со страницы исполнителя или альбома, пока раздел ещё
            # грузится: встать на тот трек, с которого уходили, как только он придёт.
            section, track = self._pending_select
            index = self._index_of(track) if section == self._section() else -1
            if index >= 0:
                self._pending_select = None
                self.list.SetSelection(index)
                return
        if first_batch and self.list.GetSelection() == wx.NOT_FOUND:
            self.list.SetSelection(0)

    def set_tracks(self, tracks):
        self._set_visible_tracks(tracks)

    def notify(self, text):
        """Уведомление в системном трее или немодальным диалогом на переднем плане."""
        if self.settings.get("notification_mode") == "dialog":
            visible_frame = self.IsShown() and not self.IsIconized()
            parent = self if visible_frame else None
            prev_focus = wx.Window.FindFocus() if visible_frame else None
            old_dlg = getattr(self, "_notify_dialog", None)
            if old_dlg is not None:
                if prev_focus is not None and wx.GetTopLevelParent(prev_focus) is old_dlg:
                    prev_focus = getattr(old_dlg, "_prev_focus", None)
                try:
                    old_dlg._closed = True
                    old_dlg.Destroy()
                except Exception:
                    pass
                self._notify_dialog = None
            dlg = NotificationDialog(parent, text, owner_frame=self, prev_focus=prev_focus)
            self._notify_dialog = dlg
            dlg.popup()
            return
        # Windows ставит всплывающие сообщения в очередь, и каждое следующее ждёт,
        # пока догорит предыдущее. Старое закрываю, чтобы новое вышло сразу.
        old = getattr(self, "_notification", None)
        if old is not None:
            try:
                old.Close()
            except Exception:
                pass
        notification = wx.adv.NotificationMessage(APP_NAME, text, self)
        notification.SetFlags(wx.ICON_INFORMATION)
        notification.Show(timeout=3)
        self._notification = notification

    def busy(self, text):
        self.status_bar.SetStatusText(text)

    def error(self, exc):
        log.error("Ошибка задачи показана пользователю:\n%s", debug.exception_details(exc))
        self.busy("Готово")
        if isinstance(exc, ymclient.TRACK_LEVEL_ERRORS):
            # Отказ по одному треку не повод для окна: хватит строки состояния.
            self.busy("Не получилось: %s" % ymclient.short_track_error(exc))
            return
        if isinstance(exc, ymclient.YandexBusyError):
            self.busy(str(exc))
            return
        if self.handle_auth_error(exc):
            return
        wx.MessageBox(str(exc), APP_NAME, wx.OK | wx.ICON_ERROR)

    def _snapshot_view_state(self, origin=None):
        """Снимок текущего экрана для возврата по Backspace."""
        return {
            "all_tracks": list(self.all_tracks),
            "selection": self.list.GetSelection(),
            "mixed": self._search_mixed,
            "plain": self._search_plain,
            "page": self._search_page,
            "finished": self._search_finished,
            "ids": set(self._search_ids),
            "origin": origin,
            "status": self._page_status,
            "page_item": self._current_page_item,
            "view_kind": self._view_kind,
            "tracks_loaded": self._tracks_loaded,
            "filter": self.filter_field.GetValue() if hasattr(self, "filter_field") else "",
        }

    def show_liked_root(self, focus=False):
        """Корневой список «Мне нравится» из шести строк с курсором на «Треки»."""
        self._begin_content_request()
        self._clear_tracks(keep_stack=False)
        self._view_kind = "liked_root"
        self._tracks_loaded = False
        self._page_status = "Мне нравится"
        self.all_tracks = [
            SearchItem("liked_cat", key, line=title)
            for title, key in LIKED_CATEGORIES
        ]
        self._update_top_controls()
        self._refresh_view()
        if self.tracks:
            self.list.SetSelection(0)
        self.busy("Мне нравится")
        if focus:
            wx.CallAfter(self._focus_track_list)

    def show_charts_root(self, focus=False):
        """Список стран чарта в обычном списке раздела «Чарт»."""
        self._begin_content_request()
        self._clear_tracks(keep_stack=False)
        self._view_kind = "chart_root"
        self._tracks_loaded = False
        self._page_status = "Чарты"
        self.all_tracks = [
            SearchItem("chart", kind, line=title) for title, kind in CHARTS
        ]
        self._update_top_controls()
        self._refresh_view()
        if self.tracks:
            self.list.SetSelection(0)
        self.busy("Чарты")
        if focus:
            wx.CallAfter(self._focus_track_list)

    def show_dislikes_root(self, focus=False):
        """Корневой список раздела «Дизлайки»: треки и исполнители."""
        self._begin_content_request()
        self._clear_tracks(keep_stack=False)
        self._view_kind = "dislikes_root"
        self._tracks_loaded = False
        self._page_status = "Дизлайки"
        self.all_tracks = [
            SearchItem("dislikes_cat", key, line=title)
            for title, key in DISLIKES_CATEGORIES
        ]
        self._update_top_controls()
        self._refresh_view()
        if self.tracks:
            self.list.SetSelection(0)
        self.busy("Дизлайки")
        if focus:
            wx.CallAfter(self._focus_track_list)

    def _open_liked_category(
        self, kind, title=None, push_stack=True, focus=True, select_item=None
    ):
        """Открыть выбранный подраздел в «Мне нравится»."""
        titles = dict(LIKED_CATEGORIES)
        label = title or titles.get(kind, kind)
        if push_stack:
            self._search_stack.append(self._snapshot_view_state())
        request_id, cancel_event = self._begin_content_request()
        self._clear_tracks(keep_stack=True)
        self._view_kind = "liked_" + kind
        self._page_status = label

        if kind == "tracks":
            self.busy("Загружаю Мне нравится: Треки...")
            log.info("Загружаю понравившиеся треки, запрос #%d", request_id)

            def progress(data):
                if request_id != self._content_request_id:
                    return
                batch, loaded, total = data
                self._append_tracks(batch)
                self.busy("Загружено %d из %d" % (loaded, total))

            def ok(tracks):
                if request_id != self._content_request_id:
                    return
                self.liked_tracks = list(tracks)
                self._liked_track_ids = {
                    track_key(t) for t in tracks if track_key(t)
                }
                self._liked_loaded = True
                self.all_tracks = list(tracks)
                self._tracks_loaded = True
                self._page_status = "Треки: %d аудио" % len(tracks)
                self._update_top_controls()
                self._refresh_view()
                if tracks:
                    self.busy("Треки: %d аудио. Backspace — назад" % len(tracks))
                else:
                    self.busy("Список пуст: Треки. Backspace — назад")
                if focus:
                    wx.CallAfter(self._focus_track_list)

            run_bg(
                lambda report: self.ym.liked_tracks(on_batch=report),
                ok,
                self.error,
                name="Мне нравится (треки)",
                on_progress=progress,
                cancel_event=cancel_event,
            )
            return

        if kind == "playlists":
            self.busy("Загружаю плейлисты...")
            log.info("Загружаю свои и понравившиеся плейлисты, запрос #%d", request_id)

            def ok_pl(result):
                if request_id != self._content_request_id:
                    return
                own_list, liked_list = result
                seen_own_kinds = {
                    str(getattr(p, "kind", ""))
                    for p in own_list
                    if getattr(p, "kind", None) is not None
                }
                local_new = [
                    p
                    for p in self._own_playlists
                    if getattr(p, "_created_locally", False)
                    and getattr(p, "kind", None) is not None
                    and str(getattr(p, "kind", "")) not in seen_own_kinds
                ]
                merged_own = local_new + list(own_list)
                self._own_playlists = list(merged_own)
                self._liked_playlist_ids = {
                    pid
                    for pl in liked_list
                    for pid in [ymclient.playlist_like_id(pl)]
                    if pid
                }
                combined = [
                    SearchItem("playlist", pl) for pl in (merged_own + list(liked_list))
                ]
                self.all_tracks = combined
                self._tracks_loaded = True
                self._page_status = "Плейлисты"
                self._update_top_controls()
                self._refresh_view()
                if select_item is not None:
                    idx = self._index_of(select_item)
                    if idx >= 0:
                        self.list.SetSelection(idx)
                if combined:
                    self.busy("Плейлисты. Backspace — назад")
                else:
                    self.busy(
                        "Плейлистов нет. Ctrl+N — создать плейлист, Backspace — назад"
                    )
                if focus:
                    wx.CallAfter(self._focus_track_list)

            run_bg(
                lambda _report: self.ym.playlists_collection(),
                ok_pl,
                self.error,
                name="плейлисты коллекции",
                cancel_event=cancel_event,
            )
            return

        loaders = {
            "albums": lambda: self.ym.liked_albums("album"),
            "artists": self.ym.liked_artists,
            "podcasts": lambda: self.ym.liked_albums("podcast"),
            "books": lambda: self.ym.liked_albums("book"),
        }
        loader = loaders.get(kind)
        if loader is None:
            return
        self._load_entity_list(
            loader,
            "Мне нравится (%s)" % label,
            "Загружаю: %s..." % label,
            kind=kind,
            label=label,
            focus=focus,
            keep_stack=True,
            view_kind="liked_" + kind,
        )

    def _open_dislikes_category(self, kind, title=None, push_stack=True, focus=True):
        """Открыть выбранный подраздел в «Дизлайки»."""
        titles = dict(DISLIKES_CATEGORIES)
        label = title or titles.get(kind, kind)
        if push_stack:
            self._search_stack.append(self._snapshot_view_state())
        if kind == "disliked_tracks":
            request_id, cancel_event = self._begin_content_request()
            self._clear_tracks(keep_stack=True)
            self._view_kind = "disliked_tracks"
            self._page_status = "Дизлайки — Треки"
            self.busy("Загружаю дизлайкнутые треки...")
            log.info("Загружаю дизлайкнутые треки, запрос #%d", request_id)

            def progress(data):
                if request_id != self._content_request_id:
                    return
                batch, loaded, total = data
                self._append_tracks(batch)
                self.busy("Загружено %d из %d" % (loaded, total))

            def ok(tracks):
                if request_id != self._content_request_id:
                    return
                self._disliked_track_ids = {
                    track_key(t) for t in tracks if track_key(t)
                }
                self.all_tracks = list(tracks)
                self._tracks_loaded = True
                self._page_status = "Дизлайкнутые треки: %d аудио" % len(tracks)
                self._update_top_controls()
                self._refresh_view()
                if tracks:
                    self.busy(
                        "Дизлайкнутые треки: %d аудио. Backspace — назад" % len(tracks)
                    )
                else:
                    self.busy("Список пуст: Дизлайкнутые треки. Backspace — назад")
                if focus:
                    wx.CallAfter(self._focus_track_list)

            run_bg(
                lambda report: self.ym.disliked_tracks(on_batch=report),
                ok,
                self.error,
                name="дизлайкнутые треки",
                on_progress=progress,
                cancel_event=cancel_event,
            )
            return

        if kind == "disliked_artists":
            self._load_entity_list(
                self.ym.disliked_artists,
                "дизлайкнутые исполнители",
                "Загружаю дизлайкнутых исполнителей...",
                kind="disliked_artists",
                label="Дизлайкнутые исполнители",
                focus=focus,
                keep_stack=True,
                view_kind="disliked_artists",
            )

    def _load_entity_list(
        self,
        loader,
        name,
        busy_text,
        kind=None,
        label=None,
        focus=True,
        keep_stack=False,
        view_kind=None,
    ):
        """Загрузить список альбомов, исполнителей, подкастов или книг."""
        request_id, cancel_event = self._begin_content_request()
        self._clear_tracks(keep_stack=keep_stack)
        if view_kind:
            self._view_kind = view_kind
        self.busy(busy_text)

        def ok(items):
            if request_id != self._content_request_id:
                return
            self.all_tracks = list(items or [])
            if kind in ("albums", "podcasts", "books", "podcast", "book"):
                for entry in self.all_tracks:
                    aid = getattr(getattr(entry, "obj", None), "id", None)
                    if aid is not None:
                        self._liked_album_ids.add(str(aid))
            elif kind == "artists":
                self._liked_artist_ids = {
                    str(getattr(entry.obj, "id", ""))
                    for entry in self.all_tracks
                    if getattr(getattr(entry, "obj", None), "id", None) is not None
                }
            elif kind == "disliked_artists":
                self._disliked_artist_ids = {
                    str(getattr(entry.obj, "id", ""))
                    for entry in self.all_tracks
                    if getattr(getattr(entry, "obj", None), "id", None) is not None
                }
            self._tracks_loaded = True
            title_text = label or name
            self._page_status = title_text
            self._update_top_controls()
            self._refresh_view()
            if self.all_tracks:
                if self._search_stack:
                    self.busy("%s. Backspace — назад" % title_text)
                else:
                    self.busy("Готово: %s" % title_text)
            else:
                if self._search_stack:
                    self.busy("Список пуст: %s. Backspace — назад" % title_text)
                else:
                    self.busy("Список пуст: %s" % title_text)
            if focus:
                wx.CallAfter(self._focus_track_list)

        run_bg(
            lambda _report: loader(),
            ok,
            self.error,
            name=name,
            cancel_event=cancel_event,
        )

    def _current_own_playlist(self):
        """Свой плейлист, если он сейчас выбран в списке или открыт на странице."""
        entry = self._selected_entry()
        if isinstance(entry, SearchItem) and entry.kind == "playlist":
            if self.ym.is_own_playlist(entry.obj):
                return entry.obj
        if (
            isinstance(self._current_page_item, SearchItem)
            and self._current_page_item.kind == "playlist"
            and self.ym.is_own_playlist(self._current_page_item.obj)
        ):
            return self._current_page_item.obj
        return None

    def _lyrics_target_track(self):
        """Трек для показа текста песни: выбранный в списке или играющий."""
        track, _index = self.selected_track()
        if track is not None:
            return track
        return self.current_track

    def load_recommendations(self, focus=False):
        """Персональные подборки дня в обычном списке раздела «Рекомендации»."""
        request_id, cancel_event = self._begin_content_request()
        self._clear_tracks(keep_stack=False)
        self._view_kind = "recommend_root"
        self.busy("Загружаю рекомендации...")

        def ok(playlists):
            if request_id != self._content_request_id:
                return
            items = [SearchItem("playlist", pl) for pl in (playlists or [])]
            self.all_tracks = items
            self._tracks_loaded = False
            self._page_status = "Подборки"
            self._update_top_controls()
            self._refresh_view()
            if items:
                self.busy("Подборки")
            else:
                self.busy("Рекомендаций нет")
            if focus:
                wx.CallAfter(self._focus_track_list)

        run_bg(
            lambda _report: self.ym.personal_playlists(),
            ok,
            self.error,
            name="рекомендации",
            cancel_event=cancel_event,
        )

    # ── моя волна ──
    def load_wave(self, first=False):
        """Попросить у Яндекса следующую порцию ленты.

        Первая порция заменяет список, остальные дописываются в конец по мере
        прослушивания. Лента бесконечная, поэтому в списке держим только
        последние треки, а старые убираем, чтобы окно не росло без предела.
        """
        if first:
            self._begin_content_request()
            self._clear_tracks(keep_stack=False)
            self._view_kind = "wave"
            self._wave_batch = None
            self._wave_session = None
            self._wave_radio_sent = False
            self._wave_queue = []
            self._wave_loaded = False
            self.busy("Включаю «Мою волну»...")
        else:
            if self._wave_loading:
                return
            self._wave_loading = True
        request_id = self._content_request_id
        queue = [] if first else list(self._wave_queue[-WAVE_QUEUE_MAX:])
        session = None if first else self._wave_session
        log.info("Волна: запрашиваю порцию, сессия %s", session or "новая")

        def ok(result):
            self._wave_loading = False
            if request_id != self._content_request_id:
                log.debug("Порция волны отброшена: запрос устарел")
                return
            tracks, batch_id, session_id = result
            if session_id:
                self._wave_session = session_id
            if not tracks:
                if first:
                    self.busy("Волна пуста")
                else:
                    log.info("Волна: порция пустая, дальше не прошу")
                    self._wave_loaded = True
                    self._wave_needing = False
                return
            for track in tracks:
                self._wave_queue.append(ymclient.wave_track_id(track))
            del self._wave_queue[:-WAVE_QUEUE_MAX]
            if batch_id:
                self._wave_batch = batch_id
            if first:
                self.all_tracks = list(tracks)
                self._tracks_loaded = True
                self._refresh_view()
                self._update_top_controls()
                ready = self._list_count_label()
                self.busy("Готово: %s" % ready if ready else "Готово")
                wx.CallAfter(self._focus_track_list)
                self._wave_start(first=True)
                return
            self.busy("Волна: подкинула ещё %d" % len(tracks))
            for track in tracks:
                if self._wave_known(track):
                    continue
                self.all_tracks.append(track)
                self._wave_add(track)
            self._wave_trim()
            self._wave_next()

        def fail(exc):
            self._wave_loading = False
            if request_id != self._content_request_id:
                return
            self._wave_needing = False
            self.error(exc)

        run_bg(
            lambda: self.ym.wave_tracks(session_id=session, queue=queue),
            ok,
            fail,
            name="моя волна",
        )

    def _wave_known(self, track):
        """Этот трек в волне уже показан?"""
        return self._index_of(track) >= 0

    def _wave_add(self, track):
        """Дописать трек в конец списка, не сбрасывая выделение."""
        query = self.filter_field.GetValue() if hasattr(self, "filter_field") else ""
        if query and not filter_tracks([track], query):
            return
        self.list.Append([display_line(track)])
        self.tracks.append(track)
        self.counter.SetLabel(self._list_count_label())
        self._update_list_visibility()

    def _wave_trim(self):
        """Оставить в списке последние треки волны: лента бесконечная."""
        extra = len(self.all_tracks) - WAVE_KEEP
        if extra <= 0:
            return
        dropped = set()
        for track in self.all_tracks[:extra]:
            key = track_key(track)
            if key is not None:
                dropped.add(key)
        if not dropped:
            return
        self.all_tracks = [
            track for track in self.all_tracks if track_key(track) not in dropped
        ]
        old = self.tracks
        self.tracks = [
            track for track in self.tracks if track_key(track) not in dropped
        ]
        if len(self.tracks) == len(old):
            return
        log.debug("Волна: убрал из списка %d старых треков", len(old) - len(self.tracks))
        self._set_visible_tracks(self.tracks)
        if self.current_track is not None:
            self.current_index = self._index_of(self.current_track)

    def _wave_left(self):
        """Сколько треков волны ещё впереди играющего."""
        if not self.tracks:
            return 0
        index = self._current_position()
        if index < 0:
            index = -1
        return len(self.tracks) - 1 - index

    def _wave_next(self):
        """Раз впереди пусто — запустить первый трек новой порции."""
        if not self._wave_needing:
            return
        self._wave_needing = False
        index = self._current_position()
        if index < 0:
            return
        self._scroll_to_current(index)
        self._auto_advance = True
        self.play_index(index + 1)

    def _scroll_to_current(self, index):
        """Показать играющий трек в списке, не выделяя его мышью."""
        try:
            if self.list.GetTopItem() + (self.list.GetCountPerPage() or 1) <= index:
                self.list.EnsureVisible(index)
        except Exception:
            log.debug("Трек %d не прокручен к виду", index)

    def _wave_start(self, first=False):
        """Вошли в раздел: выделить первый трек, играть начнёт сам пользователь."""
        if self._section() != SEC_WAVE or not self.tracks:
            return
        if self.current_track is not None and self._index_of(self.current_track) >= 0:
            return
        self.list.SetSelection(0)

    def _wave_radio_started(self):
        """Старт волны сообщаем, когда пользователь сам запустил первый трек."""
        if self._wave_radio_sent or not self._wave_session:
            return
        self._wave_radio_sent = True
        batch = self._wave_batch
        session = self._wave_session
        run_bg(
            lambda: self.ym.wave_feedback(session, batch, "radioStarted", from_=WAVE_FROM),
            lambda _result: None,
            lambda exc: log.debug("Отклик о старте волны не прошёл: %s", exc),
            name="старт волны",
        )

    def _wave_feedback_async(self, event, track=None, seconds=None):
        """Отклик уходит в фон, чтобы не задерживать звук."""
        if not self._wave_session:
            return
        batch = self._wave_batch
        session = self._wave_session
        run_bg(
            lambda: self.ym.wave_feedback(
                session, batch, event, track=track, seconds=seconds
            ),
            lambda _result: None,
            lambda exc: log.debug("Отклик волны не прошёл: %s", exc),
            name="отклик волны",
        )

    def load_charts(self):
        """Показать список стран чарта в обычном списке."""
        self.show_charts_root(focus=False)

    def _save_section_state(self, section):
        """Запомнить всё, что показано в разделе, чтобы вернуть без запросов."""
        self._section_cache[section] = {
            "all_tracks": list(self.all_tracks),
            "selection": self.list.GetSelection(),
            "loaded": self._tracks_loaded,
            "filter": self.filter_field.GetValue(),
            "search_query": self._search_query,
            "search_page": self._search_page,
            "search_total": self._search_total,
            "search_finished": self._search_finished,
            "search_ids": set(self._search_ids),
            "search_mixed": self._search_mixed,
            "search_plain": self._search_plain,
            "search_stack": list(self._search_stack),
            "page_status": self._page_status,
            "current_page_item": self._current_page_item,
            "view_kind": self._view_kind,
        }

    def _restore_section_state(self, section):
        """Показать раздел таким, каким его оставили: без загрузки и без фокуса."""
        self._begin_content_request()
        if section not in self._section_cache:
            if section == SEC_LIKED:
                self.show_liked_root(focus=False)
            elif section == SEC_CHART:
                self.show_charts_root(focus=False)
            elif section == SEC_RECOMMEND:
                self.load_recommendations()
            elif section == SEC_WAVE:
                self.load_wave(first=True)
            elif section == SEC_DISLIKES:
                self.show_dislikes_root(focus=False)
            else:
                self._clear_tracks(keep_stack=False)
                self._view_kind = "search"
                self.busy("Готово")
            return
        state = self._section_cache.get(section, {})
        self.all_tracks = list(state.get("all_tracks", []))
        self._tracks_loaded = bool(state.get("loaded", False))
        self._search_query = state.get("search_query", "")
        self._search_page = state.get("search_page", -1)
        self._search_total = state.get("search_total", 0)
        self._search_finished = state.get("search_finished", False)
        self._search_ids = set(state.get("search_ids", ()))
        self._search_mixed = bool(state.get("search_mixed", False))
        self._search_plain = bool(state.get("search_plain", False))
        self._search_stack = list(state.get("search_stack", []))
        self._page_status = state.get("page_status")
        self._current_page_item = state.get("current_page_item")
        self._view_kind = state.get("view_kind") or ""
        self._search_loading = False
        if self._view_kind == "liked_tracks" and self._current_page_item is None:
            self.liked_tracks = self.all_tracks
            self._liked_loaded = self._tracks_loaded
        self.filter_field.ChangeValue(state.get("filter", ""))
        self._update_top_controls()
        self._refresh_view()
        selection = state.get("selection", wx.NOT_FOUND)
        if 0 <= selection < len(self.tracks):
            self.list.SetSelection(selection)
        if self._page_status:
            self.busy(self._page_status)
        else:
            ready = self._list_count_label()
            self.busy("Готово: %s" % ready if ready else "Готово")
        if self.all_tracks or self._tracks_loaded:
            return
        if section == SEC_CHART:
            self.show_charts_root(focus=False)
        elif section == SEC_RECOMMEND:
            self.load_recommendations()
        elif section == SEC_WAVE:
            self.load_wave(first=True)
        elif section == SEC_DISLIKES:
            self.show_dislikes_root(focus=False)
        elif section == SEC_LIKED:
            self.show_liked_root(focus=False)

    def on_section(self, event):
        section = self._section()
        log.info("Смена раздела на номер %d", section)
        self._shuffle_order = []
        self.settings["section"] = section
        config.save(self.settings)
        self._save_section_state(self._last_section)
        self._last_section = section
        # В волну входим заново: лента живая, прежний список показывать нельзя.
        if section == SEC_WAVE:
            self._section_cache.pop(SEC_WAVE, None)
            self.load_wave(first=True)
            return
        self._restore_section_state(section)

    # ── фильтр по загруженным трекам ──
    def on_filter_text(self, event):
        """Перестраивать список не на каждую букву, а по паузе в наборе."""
        if self._filter_timer:
            self._filter_timer.Start(280, wx.TIMER_ONE_SHOT)

    def on_filter_now(self, event):
        if self._filter_timer:
            self._filter_timer.Stop()
        self._refresh_view()

    def on_filter_timer(self, event):
        self._refresh_view()

    def on_search(self, event):
        self._shuffle_order = []
        query = clean_single_line_text(self.search.GetValue()).strip()
        if not query:
            return
        if self._section() != SEC_SEARCH:
            self.section.SetSelection(SEC_SEARCH)
            self.settings["section"] = SEC_SEARCH
            config.save(self.settings)
        self._update_top_controls()
        parsed_url = ymclient.parse_music_url(query)
        if parsed_url is not None:
            self._open_music_url(query)
            return
        self._begin_content_request()
        self._clear_tracks()
        self._search_query = query
        self._search_mixed = self._search_kind == "all"
        self._focus_after_search = True
        self.busy("Ищу: %s" % query)
        self._load_next_search_page(reset=True)

    def _open_music_url(self, query):
        """Загрузить ссылку music.yandex.* любого домена и показать строку в списке."""
        request_id, cancel_event = self._begin_content_request()
        self._clear_tracks()
        self._search_query = query
        self._search_mixed = True
        self._search_finished = True
        self.busy("Открываю ссылку: %s" % query)

        def ok(entry):
            if request_id != self._content_request_id:
                return
            if entry is None:
                self.busy("По ссылке ничего не найдено")
                return
            self.all_tracks = [entry]
            self._tracks_loaded = True
            self._refresh_view(focus=True)
            if self.tracks:
                self.list.SetSelection(0)
            self.busy("По ссылке: %s" % self._entry_line(entry))

        def err(exc):
            if request_id != self._content_request_id:
                return
            self.error(exc)

        run_bg(
            lambda _report: self.ym.resolve_url(query),
            ok,
            err,
            name="открытие ссылки",
            cancel_event=cancel_event,
        )

    def on_search_kind(self, event=None):
        """Сменили вид поиска: запомнить и сразу искать заново, если есть что."""
        index = self.kind_choice.GetSelection()
        if not (0 <= index < len(ymclient.SEARCH_KIND_KEYS)):
            return
        self._search_kind = ymclient.SEARCH_KIND_KEYS[index]
        self.settings["search_kind"] = self._search_kind
        config.save(self.settings)
        log.info("Вид поиска: %s", self._search_kind)
        if self.search.GetValue().strip():
            self._focus_after_search = False
            self._research_quietly()

    def _research_quietly(self):
        """Новый поиск без переноса фокуса: пользователь ещё в списке видов."""
        self.on_search(None)
        self._focus_after_search = False

    def _append_search_tracks(self, tracks):
        """Добавить страницу в исходном порядке и убрать только дубли."""
        new_tracks = []
        for track in tracks:
            key = ymclient.entry_key(track)
            if key in self._search_ids:
                continue
            self._search_ids.add(key)
            new_tracks.append(track)
        if not new_tracks:
            return 0

        self.all_tracks.extend(new_tracks)
        visible_batch = filter_tracks(new_tracks, self.filter_field.GetValue())
        if not visible_batch:
            return len(new_tracks)

        selected = self.list.GetSelection()
        selected_track = self.tracks[selected] if 0 <= selected < len(self.tracks) else None
        self.tracks.extend(visible_batch)
        self.list.Freeze()
        self.list.Append([self._entry_line(track) for track in visible_batch])
        self.list.Thaw()
        self.counter.SetLabel(self._list_count_label())
        self._update_list_visibility()
        restored = self._index_of(selected_track)
        if restored >= 0:
            self.list.SetSelection(restored)
        elif selected == wx.NOT_FOUND and self.tracks:
            self.list.SetSelection(0)
        return len(new_tracks)

    def _load_next_search_page(self, reset=False):
        if self._section() != SEC_SEARCH:
            return
        if self._search_loading or self._search_finished or not self._search_query:
            return
        if self._search_stack:
            return  # открыт альбом или книга: выдача догрузится после возврата
        if reset:
            self._search_page = -1
            self._search_total = 0
            self._search_finished = False
            self._search_ids = set()
        request_id = self._content_request_id
        cancel_event = self._content_cancel_event
        next_page = self._search_page + 1
        self._search_loading = True
        self.busy("Ищу: %s (страница %d)" % (self._search_query, next_page + 1))

        kind = self._search_kind

        def ok(data):
            if request_id != self._content_request_id:
                return
            entries, more, page = data
            self._search_loading = False
            self._search_page = page
            added = self._append_search_tracks(entries)
            if not entries or not more or added == 0:
                self._search_finished = True
            found = self._list_count_label()
            tail = "" if self._search_finished else ", листай дальше"
            self.busy(("Найдено %s" % found if found else "Найдено") + tail)
            if self.tracks and self.list.GetSelection() == wx.NOT_FOUND:
                self.list.SetSelection(0)
            if self._focus_after_search and self.tracks:
                self._focus_after_search = False
                wx.CallAfter(self._focus_track_list)

        def err(exc):
            if request_id != self._content_request_id:
                return
            self._search_loading = False
            self.error(exc)

        run_bg(
            lambda _report: self.ym.search_page(self._search_query, kind, page=next_page),
            ok,
            err,
            name="поиск страницы",
            cancel_event=cancel_event,
        )

    def open_search_item(self, item, origin=None):
        """Enter на строке списка или переход из меню трека: показать содержимое.

        origin — откуда пришли из другого раздела: (раздел, трек). Backspace
        с такой страницы вернёт туда, на тот же трек.
        """
        if not isinstance(item, SearchItem):
            return
        if item.kind == "liked_cat":
            self._open_liked_category(
                item.obj, title=item.line, push_stack=True, focus=True
            )
            return
        if item.kind == "dislikes_cat":
            self._open_dislikes_category(
                item.obj, title=item.line, push_stack=True, focus=True
            )
            return
        snapshot = self._snapshot_view_state(origin=origin)
        request_id, cancel_event = self._begin_content_request()
        title = item.title()
        self.busy("Открываю: %s" % item.line)

        def back_to_origin():
            if origin is not None and self._section() == SEC_SEARCH:
                self._return_to_section(*origin)

        def ok(page):
            if request_id != self._content_request_id:
                return
            if not page["entries"] or page.get("empty"):
                self.busy("%s пуст: %s" % (title, item.line))
                back_to_origin()
                return
            self._search_stack.append(snapshot)
            self._current_page_item = item
            self._page_status = page["status"]
            self._search_loading = False
            self._search_mixed = page["mixed"]
            self._search_plain = page["plain"]
            self._tracks_loaded = True
            self._shuffle_order = []
            if hasattr(self, "filter_field"):
                self.filter_field.ChangeValue("")
            self.all_tracks = list(page["entries"])
            self._update_top_controls()
            self._refresh_view()
            if self.tracks:
                self.list.SetSelection(0)
            self.busy("%s. Backspace — назад" % page["status"])
            wx.CallAfter(self._focus_track_list)

        def err(exc):
            if request_id != self._content_request_id:
                return
            back_to_origin()
            self.error(exc)

        log.info("Открываю страницу: %r, пришли из %r", item, origin)
        run_bg(
            lambda _report: self.ym.open_page(item),
            ok,
            err,
            name="открытие страницы",
            cancel_event=cancel_event,
        )

    def _reload_current_page(self, focus=False):
        """Перезагрузить открытую страницу альбома, плейлиста или чарта на месте."""
        item = self._current_page_item
        if not isinstance(item, SearchItem):
            return
        request_id, cancel_event = self._begin_content_request()
        self.busy("Обновляю: %s" % item.line)

        def ok(page):
            if request_id != self._content_request_id:
                return
            self._page_status = page["status"]
            self._search_loading = False
            self._search_mixed = page["mixed"]
            self._search_plain = page["plain"]
            self._tracks_loaded = True
            self._shuffle_order = []
            self.all_tracks = list(page["entries"])
            self._update_top_controls()
            self._refresh_view(focus=focus)
            self.busy("%s. Backspace — назад" % page["status"])

        run_bg(
            lambda _report: self.ym.open_page(item),
            ok,
            self.error,
            name="обновление страницы",
            cancel_event=cancel_event,
        )

    def go_to_page(self, item):
        """Из меню трека: страница исполнителя или альбома в разделе поиска."""
        section = self._section()
        if section == SEC_SEARCH:
            self.open_search_item(item)
            return
        track, _index = self.selected_track()
        # Волна при входе собирается заново, вернуться в неё на то же место
        # нельзя: из волны Backspace ведёт к результатам поиска.
        origin = None if section == SEC_WAVE else (section, track)
        self.section.SetSelection(SEC_SEARCH)
        self.on_section(None)
        self.open_search_item(item, origin=origin)

    def _return_to_section(self, section, track):
        """Вернуться в раздел, откуда перешли на страницу, на тот же трек."""
        self.section.SetSelection(section)
        self.on_section(None)
        if track is not None:
            index = self._index_of(track)
            if index >= 0:
                self.list.SetSelection(index)
            else:
                self._pending_select = (section, track)
        wx.CallAfter(self._focus_track_list)

    def search_back(self):
        """Backspace: со страницы альбома, исполнителя, плейлиста или подраздела назад."""
        if not self._search_stack:
            return False
        self._begin_content_request()
        state = self._search_stack.pop()
        self.all_tracks = state["all_tracks"]
        self._search_mixed = state["mixed"]
        self._search_plain = state["plain"]
        self._search_page = state["page"]
        self._search_finished = state["finished"]
        self._search_ids = state["ids"]
        self._current_page_item = state.get("page_item")
        self._view_kind = state.get("view_kind", self._view_kind)
        self._tracks_loaded = bool(state.get("tracks_loaded", False))
        if hasattr(self, "filter_field"):
            self.filter_field.ChangeValue(state.get("filter", ""))
        if self._view_kind == "liked_tracks" and self._current_page_item is None:
            self.liked_tracks = self.all_tracks
            self._liked_loaded = self._tracks_loaded
        self._search_loading = False
        self._shuffle_order = []
        self._update_top_controls()
        self._refresh_view()
        index = state["selection"]
        if 0 <= index < len(self.tracks):
            self.list.SetSelection(index)
        origin = state.get("origin")
        if origin is not None:
            self._return_to_section(*origin)
            self.busy("Назад: %s" % self.section.GetString(origin[0]))
            return True
        self._page_status = state.get("status")
        if self._search_stack and self._page_status:
            self.busy("Назад. %s" % self._page_status)
        elif self._page_status:
            self.busy(self._page_status)
        elif self._section() == SEC_SEARCH:
            found = self._list_count_label()
            self.busy("Результаты поиска: %s" % found if found else "Результаты поиска")
        else:
            ready = self._list_count_label()
            self.busy("Готово: %s" % ready if ready else "Готово")
        wx.CallAfter(self._focus_track_list)
        return True

    def _maybe_load_next_search_page(self, index):
        if self._section() != SEC_SEARCH or not self.tracks:
            return
        if index >= max(0, len(self.tracks) - 3):
            self._load_next_search_page()

    def on_list_wheel(self, event):
        """Догружать страницы и при прокрутке колесом мыши."""
        event.Skip()
        if self._section() != SEC_SEARCH or not self.tracks:
            return
        if event.GetWheelRotation() >= 0:
            return
        wx.CallAfter(self._check_scroll_tail)

    def _check_scroll_tail(self):
        """Если виден хвост списка — запросить следующую страницу."""
        if self._section() != SEC_SEARCH or not self.tracks:
            return
        try:
            top = self.list.GetTopItem()
            visible = self.list.GetCountPerPage() or 1
        except Exception:
            return
        if top + visible >= max(0, self.list.GetCount() - 3):
            self._load_next_search_page()

    def on_list_dclick(self, event):
        """Двойной клик не должен запускать трек второй раз."""
        index = self.list.HitTest(event.GetPosition())
        if index == wx.NOT_FOUND or index >= len(self.tracks):
            event.Skip()
            return
        self._last_mouse_click = time.monotonic()
        self._last_mouse_index = index
        if index != self.current_index:
            wx.CallAfter(self.play_index, index)

    def on_list_selection(self, event):
        index = event.GetSelection()
        self._maybe_load_next_search_page(index)
        event.Skip()

    def on_refresh(self, event):
        self._shuffle_order = []
        section = self._section()
        if self._current_page_item is not None:
            self._reload_current_page(focus=True)
            return
        if section == SEC_LIKED:
            if self._view_kind.startswith("liked_") and self._view_kind != "liked_root":
                cat = self._view_kind[len("liked_"):]
                self._open_liked_category(cat, push_stack=False, focus=True)
            else:
                self.show_liked_root(focus=True)
        elif section == SEC_DISLIKES:
            if self._view_kind in ("disliked_tracks", "disliked_artists"):
                self._open_dislikes_category(
                    self._view_kind, push_stack=False, focus=True
                )
            else:
                self.show_dislikes_root(focus=True)
        elif section == SEC_RECOMMEND:
            self.load_recommendations(focus=True)
        elif section == SEC_WAVE:
            self.load_wave(first=True)
        elif section == SEC_CHART:
            self.show_charts_root(focus=True)
        elif self._search_query:
            self.on_search(event)

    # ── Мне нравится и дизлайки ──
    def _is_liked(self, track):
        """Лежит ли трек в Мне нравится."""
        if track is None or isinstance(track, SearchItem):
            return False
        key = track_key(track)
        if not key:
            return False
        if key in self._liked_track_ids:
            return True
        if getattr(self, "_liked_loaded", False):
            return any(track_key(item) == key for item in self.liked_tracks)
        if self._view_kind == "liked_tracks" and self._current_page_item is None:
            return True
        return False

    def _is_disliked_track(self, track):
        """Стоит ли на треке дизлайк."""
        if track is None or isinstance(track, SearchItem):
            return False
        key = track_key(track)
        if not key:
            return False
        if key in self._disliked_track_ids:
            return True
        if self._view_kind == "disliked_tracks" and self._current_page_item is None:
            return True
        return False

    def _is_item_liked(self, item):
        """Лежит ли альбом, исполнитель, плейлист, подкаст или книга в Мне нравится."""
        if not isinstance(item, SearchItem) or item.obj is None:
            return False
        if item.kind in NAV_ITEM_KINDS:
            return False
        obj = item.obj
        if item.kind in ("album", "podcast", "book"):
            aid = getattr(obj, "id", None)
            if aid is not None and str(aid) in self._liked_album_ids:
                return True
            if (
                self._current_page_item is None
                and self._view_kind in ("liked_albums", "liked_podcasts", "liked_books")
            ):
                return True
            return False
        if item.kind in ("artist", "artist_tracks"):
            aid = getattr(obj, "id", None)
            if aid is not None and str(aid) in self._liked_artist_ids:
                return True
            if self._current_page_item is None and self._view_kind == "liked_artists":
                return True
            return False
        if item.kind == "playlist":
            pid = ymclient.playlist_like_id(obj)
            if pid and pid in self._liked_playlist_ids:
                return True
            if (
                self._current_page_item is None
                and self._view_kind == "liked_playlists"
                and not self.ym.is_own_playlist(obj)
            ):
                return True
            return False
        return False

    def _is_disliked_artist(self, artist):
        """Стоит ли на исполнителе дизлайк."""
        aid = getattr(artist, "id", None)
        if aid is not None and str(aid) in self._disliked_artist_ids:
            return True
        if self._current_page_item is None and self._view_kind == "disliked_artists":
            return True
        return False

    def on_like(self, event=None):
        """Добавить выбранный трек или элемент в Мне нравится."""
        entry = self._selected_entry()
        if isinstance(entry, SearchItem):
            if entry.kind in NAV_ITEM_KINDS:
                return
            self.on_like_item(entry)
            return
        track, _index = self.selected_track()
        if not track:
            return
        if self._is_liked(track):
            self.busy("Трек уже в Мне нравится")
            return
        name = display_line(track)
        self.notify("Добавлено в Мне нравится: %s" % name)
        run_bg(
            lambda: self.ym.like(track),
            lambda _result: self._liked_added(track, name),
            self.error,
            name="лайк",
        )

    def _liked_added(self, track, name):
        key = track_key(track)
        if key:
            self._liked_track_ids.add(key)
            self._disliked_track_ids.discard(key)
        if getattr(self, "_liked_loaded", False):
            if not any(track_key(item) == key for item in self.liked_tracks):
                self.liked_tracks.insert(0, track)

    def on_like_item(self, item):
        """Добавить альбом, исполнителя, плейлист, подкаст или книгу в Мне нравится."""
        if not isinstance(item, SearchItem) or item.obj is None:
            return
        if item.kind in NAV_ITEM_KINDS:
            return
        name = "%s: %s" % (item.title(), item.line)
        self.notify("Добавлено в Мне нравится: %s" % name)

        def ok(_res):
            self._mark_entity_liked(item.kind, item.obj, liked=True)

        run_bg(
            lambda: self.ym.like_entity(item.kind, item.obj),
            ok,
            self.error,
            name="лайк элемента",
        )

    def _mark_entity_liked(self, kind, obj, liked=True):
        if kind in ("album", "podcast", "book"):
            aid = getattr(obj, "id", None)
            if aid is not None:
                if liked:
                    self._liked_album_ids.add(str(aid))
                else:
                    self._liked_album_ids.discard(str(aid))
        elif kind in ("artist", "artist_tracks"):
            aid = getattr(obj, "id", None)
            if aid is not None:
                if liked:
                    self._liked_artist_ids.add(str(aid))
                    self._disliked_artist_ids.discard(str(aid))
                else:
                    self._liked_artist_ids.discard(str(aid))
        elif kind == "playlist":
            pid = ymclient.playlist_like_id(obj)
            if pid:
                if liked:
                    self._liked_playlist_ids.add(pid)
                else:
                    self._liked_playlist_ids.discard(pid)

    def _on_menu_open(self, event):
        menu = event.GetMenu()
        if menu is not None and menu.FindItemById(self.mi_unlike.GetId()):
            entry = self._selected_entry()
            if isinstance(entry, SearchItem):
                if entry.kind in NAV_ITEM_KINDS:
                    can_like = False
                    can_unlike = False
                else:
                    can_like = not self._is_item_liked(entry)
                    can_unlike = self._is_item_liked(entry)
            else:
                track, _index = self.selected_track()
                can_like = bool(track is not None and not self._is_liked(track))
                can_unlike = bool(track is not None and self._is_liked(track))
            self.mi_like.Enable(can_like)
            self.mi_unlike.Enable(can_unlike)
            self.mi_undo_like.Enable(bool(self._removed_likes))
            own_playlist = self._current_own_playlist()
            self.mi_rename_playlist.Enable(own_playlist is not None)
            self.mi_delete_playlist.Enable(own_playlist is not None)
            track, _index = self.selected_track()
            self.mi_remove_from_playlist.Enable(
                own_playlist is not None and track is not None
            )
            self.mi_upload_ugc.Enable(own_playlist is not None)
            self.mi_lyrics.Enable(self._lyrics_target_track() is not None)
        event.Skip()

    def on_unlike(self, event=None):
        """Убрать выбранный трек или элемент из Мне нравится или дизлайков."""
        entry = self._selected_entry()
        if isinstance(entry, SearchItem):
            if entry.kind in NAV_ITEM_KINDS:
                return
            if (
                self._view_kind == "disliked_artists"
                and self._current_page_item is None
            ):
                self.on_undislike_artist(entry)
                return
            self.on_unlike_item(entry)
            return
        track, _index = self.selected_track()
        if not track:
            return
        if (
            self._view_kind == "disliked_tracks"
            and self._current_page_item is None
        ):
            self.on_undislike_track(track)
            return
        if not self._is_liked(track):
            self.busy("Этого трека нет в Мне нравится")
            return
        name = display_line(track)
        liked_tracks_view = (
            self._view_kind == "liked_tracks"
            and self._current_page_item is None
        )
        self._removed_likes.append(("track", track, name))
        self.notify("Убрано из Мне нравится: %s" % name)

        def ok(_result):
            key = track_key(track)
            if key:
                self._liked_track_ids.discard(key)
            if liked_tracks_view:
                self._remove_from_liked(track)
            else:
                self.liked_tracks = [
                    item for item in self.liked_tracks if track_key(item) != key
                ]

        run_bg(lambda: self.ym.unlike(track), ok, self.error, name="снятие лайка")

    def on_unlike_item(self, item):
        """Убрать альбом, исполнителя, плейлист, подкаст или книгу из Мне нравится."""
        if not isinstance(item, SearchItem) or item.obj is None:
            return
        if item.kind in NAV_ITEM_KINDS:
            return
        if not self._is_item_liked(item):
            self.busy("Этого элемента нет в Мне нравится")
            return
        name = "%s: %s" % (item.title(), item.line)
        self._removed_likes.append((item.kind, item, name))
        self.notify("Убрано из Мне нравится: %s" % name)
        in_library_list = (
            self._section() == SEC_LIKED
            and self._current_page_item is None
            and self._view_kind.startswith("liked_")
        )

        def ok(_res):
            self._mark_entity_liked(item.kind, item.obj, liked=False)
            if in_library_list:
                self._remove_entry_from_list(item)

        run_bg(
            lambda: self.ym.unlike_entity(item.kind, item.obj),
            ok,
            self.error,
            name="снятие лайка элемента",
        )

    def on_undo_like(self, event=None):
        """Ctrl+Z: вернуть последний снятый лайк."""
        if not self._removed_likes:
            self.busy("Нет снятых лайков для возврата")
            return
        kind, target, name = self._removed_likes.pop()
        self.notify("Возвращено в Мне нравится: %s" % name)
        if kind == "track":
            def ok(_res):
                self._liked_added(target, name)
                if (
                    self._view_kind == "liked_tracks"
                    and self._current_page_item is None
                ):
                    if self._index_of(target) < 0:
                        self.all_tracks.insert(0, target)
                        self._refresh_view()

            run_bg(lambda: self.ym.like(target), ok, self.error, name="возврат лайка")
            return

        item = target if isinstance(target, SearchItem) else SearchItem(kind, target)

        def ok_item(_res):
            self._mark_entity_liked(item.kind, item.obj, liked=True)
            kind_map = {
                "album": "liked_albums",
                "artist": "liked_artists",
                "playlist": "liked_playlists",
                "podcast": "liked_podcasts",
                "book": "liked_books",
            }
            if (
                self._view_kind == kind_map.get(item.kind)
                and self._current_page_item is None
            ):
                if self._index_of(item) < 0:
                    self.all_tracks.insert(0, item)
                    self._refresh_view()

        run_bg(
            lambda: self.ym.like_entity(item.kind, item.obj),
            ok_item,
            self.error,
            name="возврат лайка элемента",
        )

    def on_dislike_track(self, track=None):
        """Поставить дизлайк выбранному треку."""
        if track is None:
            track, _ = self.selected_track()
        if not track:
            return
        name = display_line(track)
        self.notify("Добавлено в дизлайки: %s" % name)

        def ok(_res):
            key = track_key(track)
            if key:
                self._disliked_track_ids.add(key)
                self._liked_track_ids.discard(key)
            if (
                self._view_kind == "liked_tracks"
                and self._current_page_item is None
            ):
                self._remove_from_liked(track)

        run_bg(
            lambda: self.ym.dislike_track(track),
            ok,
            self.error,
            name="дизлайк трека",
        )

    def on_undislike_track(self, track=None):
        """Снять дизлайк с трека."""
        if track is None:
            track, _ = self.selected_track()
        if not track:
            return
        name = display_line(track)
        self.notify("Убрано из дизлайков: %s" % name)
        in_disliked_view = (
            self._view_kind == "disliked_tracks"
            and self._current_page_item is None
        )

        def ok(_res):
            key = track_key(track)
            if key:
                self._disliked_track_ids.discard(key)
            if in_disliked_view:
                self._remove_entry_from_list(track)

        run_bg(
            lambda: self.ym.undislike_track(track),
            ok,
            self.error,
            name="снятие дизлайка трека",
        )

    def on_dislike_artist(self, item):
        """Поставить дизлайк исполнителю."""
        if not isinstance(item, SearchItem) or item.obj is None:
            return
        name = item.line
        self.notify("Исполнитель добавлен в дизлайки: %s" % name)

        def ok(_res):
            aid = getattr(item.obj, "id", None)
            if aid is not None:
                self._disliked_artist_ids.add(str(aid))
                self._liked_artist_ids.discard(str(aid))
            if (
                self._view_kind == "liked_artists"
                and self._current_page_item is None
            ):
                self._remove_entry_from_list(item)

        run_bg(
            lambda: self.ym.dislike_artist(item.obj),
            ok,
            self.error,
            name="дизлайк исполнителя",
        )

    def on_undislike_artist(self, item):
        """Снять дизлайк с исполнителя."""
        if not isinstance(item, SearchItem) or item.obj is None:
            return
        name = item.line
        self.notify("Исполнитель убран из дизлайков: %s" % name)
        in_disliked_view = (
            self._view_kind == "disliked_artists"
            and self._current_page_item is None
        )

        def ok(_res):
            aid = getattr(item.obj, "id", None)
            if aid is not None:
                self._disliked_artist_ids.discard(str(aid))
            if in_disliked_view:
                self._remove_entry_from_list(item)

        run_bg(
            lambda: self.ym.undislike_artist(item.obj),
            ok,
            self.error,
            name="снятие дизлайка исполнителя",
        )

    def _remove_entry_from_list(self, entry):
        """Удалить элемент из текущего списка без полной перезагрузки."""
        key = track_key(entry)
        self.all_tracks = [item for item in self.all_tracks if track_key(item) != key]
        index = self._index_of(entry)
        if index < 0:
            return
        del self.tracks[index]
        self.list.Delete(index)
        self.counter.SetLabel(self._list_count_label())
        if self.tracks:
            self.list.SetSelection(min(index, len(self.tracks) - 1))
        else:
            self.list.SetSelection(wx.NOT_FOUND)

    def _remove_from_liked(self, track):
        """Убрать трек из библиотеки и из списка, не перезагружая всё заново."""
        key = track_key(track)
        self.liked_tracks = [item for item in self.liked_tracks if track_key(item) != key]
        self._remove_entry_from_list(track)

    # ── воспроизведение ──
    def selected_track(self):
        index = self.list.GetSelection()
        if index == wx.NOT_FOUND or index >= len(self.tracks):
            return None, -1
        if isinstance(self.tracks[index], SearchItem):
            return None, -1
        return self.tracks[index], index

    def _selected_entry(self):
        """Выделенная строка списка, трек это или найденный альбом и т. п."""
        index = self.list.GetSelection()
        if index == wx.NOT_FOUND or index >= len(self.tracks):
            return None
        return self.tracks[index]

    def on_list_click(self, event):
        """Воспроизводить трек по одиночному клику мышью, не затрагивая навигацию стрелками."""
        index = self.list.HitTest(event.GetPosition())
        event.Skip()
        if index == wx.NOT_FOUND or index >= len(self.tracks):
            return

        self.list.SetSelection(index)
        self._maybe_load_next_search_page(index)
        now = time.monotonic()
        if index == self._last_mouse_index and now - self._last_mouse_click < 0.4:
            # Не запускать второй запрос при двойном клике.
            self._last_mouse_click = 0.0
            return
        self._last_mouse_click = now
        self._last_mouse_index = index
        wx.CallAfter(self.play_index, index)

    def _stream_url(self, track):
        """Получить ссылку, повторно используя свежую ссылку только в памяти."""
        quality = self.settings.get("play_quality") or ymclient.DEFAULT_QUALITY
        key = (getattr(track, "id", None) or id(track), quality)
        cached = self._stream_cache.get(key)
        now = time.monotonic()
        if cached and now - cached[0] < STREAM_CACHE_TTL:
            return cached[1]
        link = self.ym.stream_link(track, quality)
        self._stream_cache[key] = (now, link)
        self._trim_stream_cache(now)
        return link

    def _trim_stream_cache(self, now):
        """Чистить просроченное и держать кэш в пределах лимита."""
        stale = [k for k, v in self._stream_cache.items() if now - v[0] >= STREAM_CACHE_TTL]
        for key in stale:
            self._stream_cache.pop(key, None)
        extra = len(self._stream_cache) - STREAM_CACHE_LIMIT
        if extra > 0:
            oldest = sorted(self._stream_cache.items(), key=lambda item: item[1][0])
            for key, _value in oldest[:extra]:
                self._stream_cache.pop(key, None)

    def play_selected(self):
        auto = self._auto_advance
        self._auto_advance = False
        entry = self._selected_entry()
        if isinstance(entry, SearchItem):
            self.open_search_item(entry)
            return
        track, index = self.selected_track()
        if not track:
            self.busy("Трек не выбран")
            return
        if not self.player:
            wx.MessageBox(
                "Плеер не запущен, воспроизведение невозможно.",
                APP_NAME,
                wx.OK | wx.ICON_ERROR,
            )
            return
        # Волне важно знать, что трек играл и сколько: без этого она не учится.
        self._wave_played(self.current_track, "skip")
        self._play_finished()
        context = self._play_context()
        self.current_index = index
        self.current_track = track
        self._media_stopped = False
        self._wave_reported = None
        if self._section() == SEC_WAVE:
            # Засекаю начало: по этой отметке посчитаю, сколько трек играл.
            self._wave_started_at = time.monotonic()
            self._wave_radio_started()
        self._play_request_id += 1
        request_id = self._play_request_id
        self.busy("Открываю...")
        now = time.monotonic()
        rapid = now - getattr(self, "_last_play_press", 0.0) < 0.4
        self._last_play_press = now
        timer = getattr(self, "_play_timer", None)
        if timer is not None and timer.IsRunning():
            timer.Stop()
        if rapid:
            # Листают быстро: глушу прежний трек и жду, пока остановятся.
            try:
                self.player.stop()
            except Exception:
                pass

        def failed(exc):
            if request_id != self._play_request_id:
                return
            if not isinstance(exc, ymclient.TRACK_LEVEL_ERRORS):
                self.error(exc)
                return
            # Отказ по одному треку: без окна, только строка состояния.
            log.warning(
                "Трек не играет, %s:\n%s",
                "иду дальше" if auto else "остаюсь на нём",
                debug.exception_details(exc),
            )
            text = "Не играет: %s, %s" % (
                display_line(track), ymclient.short_track_error(exc)
            )
            if auto and self._auto_skips < AUTO_SKIP_LIMIT:
                self._auto_skips += 1
                self.busy(text + ", перехожу к следующему")
                self._auto_advance = True
                wx.CallAfter(self.go_next)
                return
            self._auto_skips = 0
            self.busy(text)

        def ok(link):
            if request_id != self._play_request_id:
                return
            url, note = link if isinstance(link, tuple) else (link, None)
            if not url:
                failed(ymclient.NoLinkError("Яндекс не вернул ссылку на этот трек"))
                return
            try:
                self.player.play(url)
            except Exception as exc:
                self.error(exc)
                return
            self._auto_skips = 0
            self.now.SetLabel("Играет: " + display_line(track))
            self._update_tray("Играет: " + display_line(track))
            self._panel_state("playing", track)
            self.busy("Воспроизведение" + (". " + note if note else ""))
            self._play_started(track, context)

        def fetch():
            if request_id != self._play_request_id:
                return
            run_bg(lambda: self._stream_url(track), ok, failed, name="ссылка на поток")

        if rapid:
            self._play_timer = wx.CallLater(300, fetch)
        else:
            fetch()

    def play_index(self, index):
        if 0 <= index < len(self.tracks):
            self.list.SetSelection(index)
            self.play_selected()
        else:
            self._auto_advance = False

    def play_next(self):
        """Следующий трек относительно играющего, а не старого номера."""
        self.play_index(self._step_over_items(self._current_position() + 1, 1))

    def _step_over_items(self, index, step):
        """В смешанной выдаче поиска перешагнуть через альбомы, книги и т. п."""
        while 0 <= index < len(self.tracks) and isinstance(self.tracks[index], SearchItem):
            index += step
        return index

    def shuffle_here(self):
        """Действует ли перемешивание в текущем разделе.

        Случайный порядок путает не везде: в «Моей волне» лента и так
        подстраивается под вкус, там случайный ход ломает её замысел.
        """
        return self._shuffle and self._shuffle_auto.get(self._section(), True)

    def go_next(self):
        """Вперёд по списку: случайно или по порядку — смотря что включено."""
        if self.shuffle_here():
            self.play_random()
            return
        self.play_next()

    def go_prev(self):
        """Назад: в случайном режиме — по сыгранному, иначе по списку."""
        if self.shuffle_here():
            self.play_shuffle_prev()
            return
        self.play_prev()

    def play_prev(self):
        self.play_index(self._step_over_items(self._current_position() - 1, -1))

    def on_track_end(self):
        """Естественное окончание трека: повтор, случайный или следующий."""
        self._wave_played(self.current_track, "trackFinished")
        self._play_finished(natural=True)
        self._auto_advance = True
        if self._repeat and self.current_track is not None:
            index = self._current_position()
            if index >= 0:
                self.play_index(index)
                return
        if self._section() == SEC_WAVE:
            # Волна играет до конца: если впереди пусто, сама просит добавку.
            if self._wave_left() >= WAVE_MIN_LEFT or self._wave_loaded:
                self.play_next()
                return
            self._wave_needing = True
            self._auto_advance = False
            self.busy("Подкидываю треки...")
            self.load_wave()
            return
        self.go_next()

    def _play_context(self):
        """Откуда запущен трек: раздел и плейлист, если он есть."""
        section = self._section()
        playlist_id = None
        if (
            isinstance(self._current_page_item, SearchItem)
            and self._current_page_item.kind == "playlist"
        ):
            pl = self._current_page_item.obj
            owner = (
                getattr(getattr(pl, "owner", None), "uid", None)
                or getattr(pl, "uid", None)
                or self.ym.user_id()
            )
            kind = getattr(pl, "kind", None)
            if kind is not None and owner is not None:
                playlist_id = "%s:%s" % (owner, kind)
        return {
            "section": section,
            "from": PLAY_SOURCES.get(section, "desktop_win"),
            "playlist_id": playlist_id,
        }

    def _play_started(self, track, context):
        """Трек зазвучал: отчёт о начале, а в волне ещё и «трек начат»."""
        length = (getattr(track, "duration_ms", 0) or 0) / 1000.0
        session = dict(context)
        session.update(
            track=track,
            play_id=str(uuid.uuid4()),
            started=time.monotonic(),
            length=length,
        )
        self._play_session = session
        self._play_report_async(session, 0, 0)
        if context["section"] == SEC_WAVE:
            self._wave_track = track
            self._wave_feedback_async("trackStarted", track=track)
        else:
            self._wave_track = None

    def _play_finished(self, natural=False):
        """Трек доиграл, пропущен или остановлен: итоговый отчёт, один раз."""
        session = self._play_session
        self._play_session = None
        if session is None:
            return
        length = session["length"]
        if natural and length:
            end = length
        else:
            end = self.player.position() if self.player else 0
        played = time.monotonic() - session["started"]
        if length:
            played = min(played, length)
        self._play_report_async(session, played, end)

    def _play_report_async(self, session, played, end):
        """Отчёт уходит в фон, чтобы не задерживать звук."""
        run_bg(
            lambda: self.ym.play_report(
                session["track"], session["from"], session["play_id"],
                playlist_id=session["playlist_id"], length=session["length"],
                total=played, end=end,
            ),
            lambda _result: None,
            lambda exc: log.debug("Отчёт о прослушивании не прошёл: %s", exc),
            name="отчёт о прослушивании",
        )

    def _wave_played(self, track, event):
        """Сказать волне, что трек доиграл или пропущен, один раз на трек."""
        # Отклик только по треку, который реально запускался в волне.
        if track is None or self._wave_track is not track:
            return
        if self._wave_reported is track:
            return
        self._wave_reported = track
        position = self._index_of(track)
        seconds = 0
        if position >= 0:
            seconds = self._wave_seconds(position)
        self._wave_feedback_async(event, track=track, seconds=seconds)

    def _wave_seconds(self, index):
        """Сколько играл трек волны — из отметки начала."""
        if self._section() != SEC_WAVE or not (0 <= index < len(self.tracks)):
            return 0
        key = track_key(self.tracks[index])
        started = self._wave_started_at
        if started is None:
            return 0
        seconds = max(0, int(time.monotonic() - started))
        log.debug("Волна: трек %s играл %d с", key, seconds)
        return seconds

    def play_random(self):
        """Вперёд в случайном режиме: по порядку перемешивания или случайный трек."""
        if self._mode == MODE_RANDOM:
            self._play_any_random()
        else:
            self._step_shuffle(1)

    def play_shuffle_prev(self):
        """Назад в случайном режиме: так же, как вперёд, только в другую сторону."""
        if self._mode == MODE_RANDOM:
            self._play_any_random()
        else:
            self._step_shuffle(-1)

    def _play_any_random(self):
        """Режим «случайный трек»: любой трек списка, кроме играющего."""
        indices = self._track_indices()
        if not indices:
            return
        current = self._current_position()
        choices = [i for i in indices if i != current]
        if not choices:
            choices = [current] if current >= 0 else [0]
        self.play_index(random.choice(choices))

    def _new_shuffle_order(self, first):
        """Случайный порядок всего списка; играющий трек в нём первый."""
        rest = [i for i in self._track_indices() if i != first]
        random.shuffle(rest)
        self._shuffle_order = ([first] if first >= 0 else []) + rest
        log.info("Новый порядок перемешивания: %d треков", len(self._shuffle_order))

    def _step_shuffle(self, step):
        """Режим перемешивания: шаг по заранее составленному порядку."""
        total = len(self._track_indices())
        if total == 0:
            return
        current = self._current_position()
        order = self._shuffle_order
        if len(order) != total or (current >= 0 and current not in order):
            self._new_shuffle_order(current)
            order = self._shuffle_order
        pos = order.index(current) if current in order else -1
        target = pos + step
        if target >= len(order):
            # Порядок кончился: составляю новый, повторов до его конца нет.
            self._new_shuffle_order(-1)
            order = self._shuffle_order
            if len(order) > 1 and order[0] == current:
                order[0], order[-1] = order[-1], order[0]
            target = 0
        elif target < 0:
            target = len(order) - 1
        self.play_index(order[target])

    def _set_mode(self, mode):
        self._mode = mode
        self._shuffle = mode != MODE_OFF
        self._shuffle_order = []
        self.mi_shuffle.Check(mode == MODE_SHUFFLE)
        self.mi_random.Check(mode == MODE_RANDOM)
        self.settings["shuffle_mode"] = mode
        config.save(self.settings)

    def on_toggle_repeat(self, event=None):
        self._repeat = not self._repeat
        self.mi_repeat.Check(self._repeat)
        self.settings["repeat"] = self._repeat
        config.save(self.settings)
        self.notify("Повтор включён" if self._repeat else "Повтор выключен")

    def on_toggle_shuffle(self, event=None):
        on = self._mode != MODE_SHUFFLE
        self._set_mode(MODE_SHUFFLE if on else MODE_OFF)
        self.notify(
            "Режим перемешивания включён" if on else "Режим перемешивания выключен"
        )

    def on_toggle_random(self, event=None):
        on = self._mode != MODE_RANDOM
        self._set_mode(MODE_RANDOM if on else MODE_OFF)
        self.notify(
            "Режим случайный трек включён" if on else "Режим случайный трек выключен"
        )

    def change_volume(self, delta):
        if not self.player:
            return
        value = max(0, min(100, self.player.volume + delta))
        self.player.volume = value
        self.settings["volume"] = value
        config.save(self.settings)
        self.busy("Громкость %d" % value)

    # ── клавиши ──
    def on_activate(self, event):
        """Возвращать клавиатурный фокус в список при активации окна."""
        if event.GetActive():
            focused = wx.Window.FindFocus()
            search_controls = (
                self.search,
                getattr(self, "section", None),
                getattr(self, "filter_field", None),
            )
            if focused is None or focused not in search_controls:
                self._focus_track_list()
        event.Skip()

    def on_char_hook(self, event):
        """Обработать основные команды независимо от текущего фокуса."""
        focused = wx.Window.FindFocus()
        origin = event.GetEventObject()
        target = origin if isinstance(origin, wx.Window) else (focused or self)
        top = wx.GetTopLevelParent(target)
        if top is not None and top is not self:
            event.Skip()
            return
        code = event.GetKeyCode()
        media = {
            getattr(wx, "WXK_MEDIA_PLAY_PAUSE", -1): self.on_media_play,
            getattr(wx, "WXK_MEDIA_STOP", -1): self.on_media_stop,
            getattr(wx, "WXK_MEDIA_NEXT_TRACK", -1): self.on_media_next,
            getattr(wx, "WXK_MEDIA_PREV_TRACK", -1): self.on_media_prev,
        }
        if code in media and code != -1:
            # Медиаклавиши приходят через медиапанель Windows.
            event.Skip()
            return
        text_or_control = (wx.TextCtrl, wx.Choice, wx.Button)
        if code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER) and event.AltDown():
            self.on_track_info()
            return
        if code == wx.WXK_ESCAPE:
            if event.ShiftDown() and not event.ControlDown() and not event.AltDown():
                self.minimize_to_tray()
                return
            if not event.ShiftDown() and not event.ControlDown() and not event.AltDown():
                self.on_menu_pause()
                return
        if (
            code == ord("Z")
            and event.ControlDown()
            and not event.ShiftDown()
            and not event.AltDown()
        ):
            if isinstance(focused, wx.TextCtrl) and focused.IsEditable() and focused.CanUndo():
                event.Skip()
                return
            self.on_undo_like()
            return
        if (
            code == ord("N")
            and event.ControlDown()
            and not event.ShiftDown()
            and not event.AltDown()
        ):
            self.on_create_playlist()
            return
        if code == wx.WXK_F10 and event.ShiftDown() and focused is self.list:
            self.show_track_menu()
            return
        if event.ControlDown() and code == wx.WXK_SPACE:
            self.on_download(event)
            return
        if (
            code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER)
            and event.ShiftDown()
            and not event.ControlDown()
            and focused is self.list
        ):
            self.on_like()
            return
        if (
            code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER)
            and not event.ControlDown()
            and not event.ShiftDown()
            and not isinstance(focused, text_or_control)
        ):
            self._focus_track_list()
            self.play_selected()
            return
        event.Skip()

    def on_search_key(self, event):
        event.Skip()

    def on_key(self, event):
        code = event.GetKeyCode()
        ctrl = event.ControlDown()
        shift = event.ShiftDown()
        log.debug("Клавиша в списке треков: код %s, ctrl=%s, shift=%s", code, ctrl, shift)
        if code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER) and not ctrl and not shift:
            self.play_selected()
        elif code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER) and shift and not ctrl:
            self.on_like()
        elif code in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE) and not ctrl and not shift:
            if (
                self._section() in (SEC_LIKED, SEC_DISLIKES)
                and self._current_page_item is None
            ):
                self.on_unlike()
        elif code == wx.WXK_SPACE and shift and not ctrl:
            self.mark_all_visible()
        elif code == wx.WXK_SPACE and not shift and not ctrl:
            track, _ = self.selected_track()
            if track:
                self.toggle_mark(track)
        elif code == wx.WXK_ESCAPE:
            if not self.player:
                self.busy("Плеер не запущен")
                return
            paused = self.player.toggle_pause()
            self._panel_state("paused" if paused else "playing")
            self.busy("Пауза" if paused else "Воспроизведение")
        elif ctrl and code == wx.WXK_LEFT and self.player:
            self.player.seek(-2)
        elif ctrl and code == wx.WXK_RIGHT and self.player:
            self.player.seek(2)
        elif ctrl and code == wx.WXK_UP:
            self.change_volume(5)
        elif ctrl and code == wx.WXK_DOWN:
            self.change_volume(-5)
        elif shift and code == wx.WXK_RIGHT:
            self.go_next()
        elif shift and code == wx.WXK_LEFT:
            self.go_prev()
        elif ctrl and code == ord("X") and self.player:
            self.player.restart()
        elif code == wx.WXK_BACK and not ctrl and not shift:
            if not self.search_back():
                event.Skip()
        elif ctrl and code == ord("F"):
            if self._section() == SEC_SEARCH:
                self.search.SetFocus()
            elif self.filter_field.IsShown():
                self.filter_field.SetFocus()
        else:
            event.Skip()

    # ── действия из меню ──
    def seek(self, seconds):
        if self.player:
            self.player.seek(seconds)

    # ── устройство вывода звука ──
    def _fill_devices(self, devices):
        """Показать устройства в списке, сохранив выбранное."""
        if not hasattr(self, "device_choice"):
            return
        if not devices:
            devices = [("auto", "По умолчанию")]
        if wx.Window.FindFocus() is self.device_choice:
            # Пока пользователь в списке, не перестраиваем его под курсором.
            self._pending_devices = list(devices)
            log.info("Список устройств обновлю, когда фокус уйдёт с него")
            return
        saved = self.settings.get("audio_device") or "auto"
        names = [name for name, _title in devices]
        if "auto" not in names:
            devices = [("auto", "По умолчанию")] + list(devices)
            names = ["auto"] + names
        chosen = saved if saved in names else "auto"
        if chosen != saved:
            log.info("Устройство «%s» сейчас не подключено, играю на «По умолчанию»", saved)
        # Сохранённый выбор не трогаю: подключат устройство снова — вернусь на него.
        if self.player and self.player.device() != chosen:
            self.player.set_device(chosen)
        titles = [title for _name, title in devices]
        shown = [self.device_choice.GetString(i) for i in range(self.device_choice.GetCount())]
        self._device_items = list(devices)
        if (
            titles != shown
            or self.device_choice.GetSelection() == wx.NOT_FOUND
            or self.device_choice.GetSelection() != names.index(chosen)
        ):
            self.device_choice.Freeze()
            self.device_choice.Set(titles)
            self.device_choice.SetSelection(names.index(chosen))
            self.device_choice.Thaw()
            log.info("Устройств вывода: %d", len(titles))
        self._update_device_now()

    def _update_device_now(self):
        """Надпись рядом с полем: на чём сейчас играет звук."""
        if not hasattr(self, "device_now"):
            return
        index = self.device_choice.GetSelection()
        if 0 <= index < len(getattr(self, "_device_items", [])):
            title = self._device_items[index][1]
        else:
            title = "неизвестно"
        self.device_now.SetLabel("Звук: %s" % title)
        self.content_panel.Layout()

    def on_devices_changed(self, devices):
        """Мир сообщил новый список устройств — показать его в окне."""
        wx.CallAfter(self._fill_devices, devices)

    def on_device_choice(self, event=None):
        """Выбрано другое устройство — переключить звук сразу."""
        index = self.device_choice.GetSelection()
        items = getattr(self, "_device_items", [])
        if not (0 <= index < len(items)):
            return
        name, title = items[index]
        if not self.player:
            self._update_device_now()
            return
        if self.player.set_device(name):
            self.settings["audio_device"] = name
            config.save(self.settings)
            self._update_device_now()
            self.busy("Звук: " + title)
        else:
            self.busy("Устройство «%s» не переключилось" % title)

    def on_device_leave(self, event):
        """Ушли со списка устройств — показать отложенный новый список."""
        event.Skip()
        pending = getattr(self, "_pending_devices", None)
        if pending is not None:
            self._pending_devices = None
            wx.CallAfter(self._fill_devices, pending)

    def on_menu_pause(self, event=None):
        if not self.player:
            self.busy("Плеер не запущен")
            return
        paused = self.player.toggle_pause()
        self._panel_state("paused" if paused else "playing")
        self.busy("Пауза" if paused else "Воспроизведение")

    def on_menu_restart(self, event=None):
        if self.player:
            self.player.restart()

    def on_menu_next(self, event=None):
        self.go_next()

    def on_menu_prev(self, event=None):
        self.go_prev()

    def on_menu_mark(self, event=None):
        track, _index = self.selected_track()
        if track:
            self.toggle_mark(track)

    def on_menu_unmark(self, event=None):
        index = self.marked_list.GetSelection()
        if index == wx.NOT_FOUND or index >= len(self._marked):
            self.busy("В отмеченных ничего не выбрано")
            return
        del self._marked[index]
        self._refresh_marked()

    def on_menu_focus_search(self, event=None):
        if self._section() == SEC_SEARCH:
            self.search.SetFocus()
        elif self.filter_field.IsShown():
            self.filter_field.SetFocus()

    def _build_playlist_submenu(self, tracks_to_add, handlers):
        """Подменю добавления одного или нескольких треков в свой плейлист."""
        submenu = wx.Menu()
        for pl in self._own_playlists:
            title = getattr(pl, "title", None) or "Без названия"
            item = submenu.Append(wx.ID_ANY, title)
            handlers[item.GetId()] = (
                lambda pl=pl, batch=list(tracks_to_add): self._add_tracks_to_playlist(pl, batch)
            )
        if self._own_playlists:
            submenu.AppendSeparator()
        new_item = submenu.Append(wx.ID_ANY, "Новый плейлист...")
        handlers[new_item.GetId()] = (
            lambda batch=list(tracks_to_add): self._create_playlist_and_add(batch)
        )
        submenu.Bind(wx.EVT_MENU, lambda e: handlers[e.GetId()]())
        return submenu

    def _popup_menu_entries(self, entries_spec):
        """Показать всплывающее меню из обычных пунктов и вложенных подменю."""
        menu = wx.Menu()
        handlers = {}
        for spec in entries_spec:
            if spec is None:
                menu.AppendSeparator()
                continue
            title, action = spec
            if callable(action):
                item = menu.Append(wx.ID_ANY, title)
                handlers[item.GetId()] = action
            else:
                submenu = action(handlers)
                menu.AppendSubMenu(submenu, title)
        menu.Bind(wx.EVT_MENU, lambda e: handlers[e.GetId()]())
        self.list.PopupMenu(menu)
        menu.Destroy()
        self._focus_track_list()

    def show_track_menu(self):
        """Меню действий над треком или элементом по Shift+F10 и клавише контекстного меню."""
        own_pl = self._current_own_playlist()
        in_playlists_list = (
            self._view_kind == "liked_playlists"
            and self._current_page_item is None
        )
        if not self.tracks:
            spec = []
            if own_pl is not None:
                spec.append((
                    "Загрузить свои треки...",
                    lambda pl=own_pl: self.on_upload_ugc_playlist(pl),
                ))
                spec.append((
                    "Переименовать плейлист",
                    lambda pl=own_pl: self.on_rename_playlist_item(pl),
                ))
                spec.append((
                    "Удалить плейлист",
                    lambda pl=own_pl: self.on_delete_playlist_item(pl),
                ))
            if in_playlists_list or own_pl is not None:
                spec.append(("Создать плейлист...", self.on_create_playlist))
            if self._removed_likes:
                spec.append(("Вернуть снятый лайк", self.on_undo_like))
            if spec:
                self._popup_menu_entries(spec)
            return
        entry = self._selected_entry()
        if isinstance(entry, SearchItem):
            spec = [("Открыть", lambda item=entry: self.open_search_item(item))]
            if entry.kind in NAV_ITEM_KINDS:
                if entry.kind == "liked_cat" and entry.obj == "playlists":
                    spec.append(("Создать плейлист...", self.on_create_playlist))
                if self._removed_likes:
                    spec.append(("Вернуть снятый лайк", self.on_undo_like))
                self._popup_menu_entries(spec)
                return
            if entry.kind in ("album", "podcast", "book"):
                spec.append((
                    download_release_title(entry),
                    lambda item=entry: self.on_download_album(item, as_audiobook=False),
                ))
                spec.append((
                    "Скачать как аудиокнигу",
                    lambda item=entry: self.on_download_album(item, as_audiobook=True),
                ))
            if entry.kind == "playlist" and self.ym.is_own_playlist(entry.obj):
                spec.append((
                    "Загрузить свои треки...",
                    lambda pl=entry.obj: self.on_upload_ugc_playlist(pl),
                ))
                spec.append((
                    "Переименовать плейлист",
                    lambda pl=entry.obj: self.on_rename_playlist_item(pl),
                ))
                spec.append((
                    "Удалить плейлист",
                    lambda pl=entry.obj: self.on_delete_playlist_item(pl),
                ))
            if entry.kind == "playlist" or in_playlists_list:
                spec.append(("Создать плейлист...", self.on_create_playlist))
            if entry.kind in ("album", "podcast", "book", "artist", "playlist"):
                if self._is_item_liked(entry):
                    spec.append((
                        "Убрать из Мне нравится",
                        lambda item=entry: self.on_unlike_item(item),
                    ))
                else:
                    spec.append((
                        "Добавить в Мне нравится",
                        lambda item=entry: self.on_like_item(item),
                    ))
            if entry.kind == "artist":
                if self._is_disliked_artist(entry.obj):
                    spec.append((
                        "Убрать из дизлайков",
                        lambda item=entry: self.on_undislike_artist(item),
                    ))
                else:
                    spec.append((
                        "Поставить дизлайк",
                        lambda item=entry: self.on_dislike_artist(item),
                    ))
            if self._removed_likes:
                spec.append(("Вернуть снятый лайк", self.on_undo_like))
            self._popup_menu_entries(spec)
            return

        track, index = self.selected_track()
        spec = [
            ("Воспроизвести", lambda: self.play_selected()),
            ("Скачать трек", lambda: self.on_download(None)),
            ("Скачать выбранные", lambda: self.on_download_marked(None)),
            ("Отметить трек или снять отметку", self.on_menu_mark),
            ("Отметить все треки списка", self.mark_all_visible),
        ]
        if track is not None and own_pl is not None and index >= 0:
            spec.append((
                "Удалить из плейлиста",
                lambda pl=own_pl, pos=index: self.on_remove_track_from_playlist(pl, pos),
            ))
        if track is not None and self._is_liked(track):
            spec.append(("Убрать из Мне нравится", self.on_unlike))
        else:
            spec.append(("Добавить в Мне нравится", self.on_like))
        if track is not None:
            if self._is_disliked_track(track):
                spec.append((
                    "Убрать из дизлайков",
                    lambda t=track: self.on_undislike_track(t),
                ))
            else:
                spec.append((
                    "Поставить дизлайк",
                    lambda t=track: self.on_dislike_track(t),
                ))
            spec.append((
                "Добавить в плейлист",
                lambda handlers, t=track: self._build_playlist_submenu([t], handlers),
            ))
        if self._marked:
            spec.append((
                "Добавить выбранные в плейлист",
                lambda handlers, batch=list(self._marked): self._build_playlist_submenu(batch, handlers),
            ))
        if own_pl is not None:
            spec.append((
                "Загрузить свои треки...",
                lambda pl=own_pl: self.on_upload_ugc_playlist(pl),
            ))
        if self._removed_likes:
            spec.append(("Вернуть снятый лайк", self.on_undo_like))
        artists, album = self._track_pages(track)
        if len(artists) == 1:
            spec.append((
                "Перейти к исполнителю: %s" % artists[0].line,
                lambda page=artists[0]: self.go_to_page(page),
            ))
        elif len(artists) > 1:
            def _artists_submenu(handlers, pages=list(artists)):
                submenu = wx.Menu()
                for page in pages:
                    item = submenu.Append(wx.ID_ANY, page.line)
                    handlers[item.GetId()] = lambda page=page: self.go_to_page(page)
                submenu.Bind(wx.EVT_MENU, lambda e: handlers[e.GetId()]())
                return submenu

            spec.append(("Перейти к исполнителю", _artists_submenu))
        if album is not None:
            spec.append((
                "%s: %s"
                % (
                    go_to_album_title(album),
                    ymclient.full_title(album.obj, "без названия"),
                ),
                lambda page=album: self.go_to_page(page),
            ))
        spec.append(("Текст песни", self.on_lyrics))
        spec.append(("Сведения о треке", self.on_track_info))
        self._popup_menu_entries(spec)

    def on_download_album(self, item, as_audiobook=False):
        """Скачать альбом, сингл, подкаст или книгу в отдельную папку с нумерацией."""
        album_obj = getattr(item, "obj", None)
        album_id = getattr(album_obj, "id", None)
        if not album_id:
            self.busy("Не удалось определить идентификатор альбома")
            return
        label = "как аудиокнигу" if as_audiobook else "альбомом"
        self.busy("Готовлю скачивание %s: %s..." % (label, item.line))

        def ok(result):
            album, raw_tracks = result
            if not raw_tracks:
                self.busy("Нет доступных записей для скачивания")
                return
            tracks = list(raw_tracks)
            is_podcast = ymclient.album_kind(album) == "podcast"
            if is_podcast:
                tracks.reverse()
            total = len(tracks)
            width = max(2, len(str(total)))
            subfolder = ymclient.safe_filename(
                ymclient.full_title(album or album_obj, "Альбом")
            )
            prepared = []
            for idx, orig in enumerate(tracks, 1):
                cloned = copy.copy(orig)
                cloned._download_subfolder = subfolder
                if as_audiobook:
                    cloned._download_filename = "%0*d" % (width, idx)
                    cloned._custom_track_number = idx
                    cloned._custom_track_total = total
                else:
                    cloned._download_filename = "%0*d - %s" % (
                        width,
                        idx,
                        ymclient.full_title(orig),
                    )
                    if is_podcast:
                        cloned._custom_track_number = idx
                        cloned._custom_track_total = total
                prepared.append(cloned)
            self.notify(
                "Добавлено в очередь (%s): %d" % (subfolder, len(prepared))
            )
            self.enqueue_download(prepared)

        run_bg(
            lambda: self.ym.album_with_tracks(album_id),
            ok,
            self.error,
            name="подготовка скачивания альбома",
        )

    def _add_tracks_to_playlist(self, playlist, tracks):
        """Добавить один или несколько треков в свой плейлист."""
        batch = [t for t in (tracks or []) if t is not None and not isinstance(t, SearchItem)]
        if not batch:
            self.busy("Нет треков для добавления")
            return
        pl_title = getattr(playlist, "title", None) or "Плейлист"
        pl_kind = getattr(playlist, "kind", None)
        if pl_kind is None:
            self.busy("Не удалось определить идентификатор плейлиста")
            return
        self.busy("Добавляю в плейлист «%s»..." % pl_title)

        def worker():
            updated = self.ym.add_tracks_to_playlist(pl_kind, batch)
            return updated, len(batch)

        def ok(result):
            updated, added = result
            if updated is not None and pl_kind is not None:
                for i, existing in enumerate(self._own_playlists):
                    if str(getattr(existing, "kind", "")) == str(pl_kind):
                        self._own_playlists[i] = updated
                        break
            if added == 1:
                msg = "Добавлено в «%s»: %s" % (pl_title, display_line(batch[0]))
            else:
                msg = "Добавлено треков в «%s»: %d" % (pl_title, added)
            self.busy(msg)
            self.notify(msg)

        run_bg(worker, ok, self.error, name="добавление в плейлист")

    def on_create_playlist(self, event=None):
        """Создать свой новый пустой плейлист (Ctrl+N или из меню)."""
        self._create_playlist_and_add([])

    def _playlist_display_title(self, playlist):
        return ymclient.full_title(playlist, "Плейлист")

    def _replace_own_playlist(self, playlist, updated):
        """Подменить свой плейлист в списках после переименования."""
        kind = getattr(playlist, "kind", None)
        if updated is None or kind is None:
            return
        try:
            updated._is_own = True
        except Exception:
            pass
        self._own_playlists = [
            updated if str(getattr(item, "kind", "")) == str(kind) else item
            for item in self._own_playlists
        ]
        new_item = SearchItem("playlist", updated)
        old_key = track_key(SearchItem("playlist", playlist))

        def replace(items):
            return [
                new_item if track_key(item) == old_key else item
                for item in items
            ]

        self.all_tracks = replace(self.all_tracks)
        if (
            isinstance(self._current_page_item, SearchItem)
            and track_key(self._current_page_item) == old_key
        ):
            self._current_page_item = new_item
        for frame_state in self._search_stack:
            frame_state["all_tracks"] = replace(frame_state.get("all_tracks", []))
            page_item = frame_state.get("page_item")
            if isinstance(page_item, SearchItem) and track_key(page_item) == old_key:
                frame_state["page_item"] = new_item
        self._refresh_view()

    def _drop_own_playlist(self, playlist):
        """Убрать удалённый свой плейлист из списков."""
        kind = getattr(playlist, "kind", None)
        key = track_key(SearchItem("playlist", playlist))
        self._own_playlists = [
            item
            for item in self._own_playlists
            if kind is None or str(getattr(item, "kind", "")) != str(kind)
        ]

        def drop(items):
            return [item for item in items if track_key(item) != key]

        opened = (
            isinstance(self._current_page_item, SearchItem)
            and track_key(self._current_page_item) == key
        )
        if opened:
            self._current_page_item = None
            self.all_tracks = []
            self.tracks = []
        else:
            self.all_tracks = drop(self.all_tracks)
        for frame_state in self._search_stack:
            frame_state["all_tracks"] = drop(frame_state.get("all_tracks", []))
            if track_key(frame_state.get("page_item")) == key:
                frame_state["page_item"] = None
        self._refresh_view()

    def on_rename_playlist(self, event=None):
        playlist = self._current_own_playlist()
        if playlist is not None:
            self.on_rename_playlist_item(playlist)

    def on_rename_playlist_item(self, playlist):
        """Спросить новое имя и переименовать свой плейлист."""
        if playlist is None or not self.ym.is_own_playlist(playlist):
            return
        dlg = NewPlaylistDialog(self)
        dlg.SetTitle("Переименовать плейлист")
        dlg.title_field.ChangeValue(self._playlist_display_title(playlist))
        dlg.title_field.SelectAll()
        res = dlg.ShowModal()
        title = dlg.playlist_title()
        dlg.Destroy()
        if res != wx.ID_OK or not title:
            return
        self.busy("Переименовываю плейлист в «%s»..." % title)

        def ok(updated):
            if updated is None:
                self.busy("Яндекс не переименовал плейлист")
                return
            self._replace_own_playlist(playlist, updated)
            message = "Плейлист переименован: %s" % title
            self.busy(message)
            self.notify(message)

        run_bg(
            lambda: self.ym.rename_playlist(playlist, title),
            ok,
            self.error,
            name="переименование плейлиста",
        )

    def on_delete_playlist(self, event=None):
        playlist = self._current_own_playlist()
        if playlist is not None:
            self.on_delete_playlist_item(playlist)

    def on_delete_playlist_item(self, playlist):
        """Удалить свой плейлист после подтверждения."""
        if playlist is None or not self.ym.is_own_playlist(playlist):
            return
        title = self._playlist_display_title(playlist)
        answer = wx.MessageBox(
            "Удалить плейлист «%s»?" % title,
            "Удалить плейлист",
            wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION,
            self,
        )
        if answer != wx.YES:
            return
        self.busy("Удаляю плейлист «%s»..." % title)

        def ok(_result):
            self._drop_own_playlist(playlist)
            message = "Плейлист удалён: %s" % title
            self.busy(message)
            self.notify(message)

        run_bg(
            lambda: self.ym.delete_playlist(playlist),
            ok,
            self.error,
            name="удаление плейлиста",
        )

    def on_remove_from_playlist(self, event=None):
        playlist = self._current_own_playlist()
        track, index = self.selected_track()
        if playlist is not None and track is not None and index >= 0:
            self.on_remove_track_from_playlist(playlist, index)

    def on_remove_track_from_playlist(self, playlist, index):
        """Убрать выбранный трек из открытого своего плейлиста."""
        if playlist is None or not self.ym.is_own_playlist(playlist):
            return
        if index < 0 or index >= len(self.tracks):
            return
        track = self.tracks[index]
        if isinstance(track, SearchItem):
            return
        try:
            full_index = self.all_tracks.index(track)
        except ValueError:
            full_index = index
        title = display_line(track)
        self.busy("Удаляю из плейлиста: %s" % title)

        def ok(updated):
            if updated is not None:
                self._replace_own_playlist(playlist, updated)
            self._remove_entry_from_list(track)
            message = "Удалено из плейлиста: %s" % title
            self.busy(message)
            self.notify(message)

        run_bg(
            lambda: self.ym.remove_track_from_playlist(playlist, full_index),
            ok,
            self.error,
            name="удаление из плейлиста",
        )

    def _create_playlist_and_add(self, tracks):
        """Создать новый плейлист и при необходимости добавить в него треки."""
        dlg = NewPlaylistDialog(self)
        res = dlg.ShowModal()
        title = dlg.playlist_title()
        dlg.Destroy()
        if res != wx.ID_OK or not title:
            return
        self.busy("Создаю плейлист «%s»..." % title)

        def ok(playlist):
            if playlist is None:
                self.busy("Яндекс не создал плейлист")
                return
            try:
                playlist._is_own = True
                playlist._created_locally = True
            except Exception:
                pass
            pl_kind = getattr(playlist, "kind", None)
            self._own_playlists = [
                p
                for p in self._own_playlists
                if pl_kind is None or str(getattr(p, "kind", "")) != str(pl_kind)
            ]
            self._own_playlists.insert(0, playlist)
            new_item = SearchItem("playlist", playlist)
            for frame_state in self._search_stack:
                if (
                    frame_state.get("view_kind") == "liked_playlists"
                    and frame_state.get("page_item") is None
                ):
                    existing = frame_state.get("all_tracks", [])
                    if not any(track_key(x) == track_key(new_item) for x in existing):
                        existing.insert(0, new_item)
            if (
                self._view_kind == "liked_playlists"
                and self._current_page_item is None
            ):
                self.all_tracks = [
                    x for x in self.all_tracks if track_key(x) != track_key(new_item)
                ]
                self.all_tracks.insert(0, new_item)
                self._tracks_loaded = True
                self._page_status = "Плейлисты"
                self._update_top_controls()
                self._refresh_view()
                idx = self._index_of(new_item)
                if idx >= 0:
                    self.list.SetSelection(idx)
                wx.CallAfter(self._focus_track_list)
            elif (
                not tracks
                and self._section() == SEC_LIKED
                and self._view_kind == "liked_root"
                and self._current_page_item is None
            ):
                self._open_liked_category(
                    "playlists",
                    push_stack=True,
                    focus=True,
                    select_item=new_item,
                )
            if tracks:
                self._add_tracks_to_playlist(playlist, tracks)
            else:
                msg = "Создан плейлист: %s" % title
                self.busy(msg)
                self.notify(msg)

        run_bg(
            lambda: self.ym.create_playlist(title),
            ok,
            self.error,
            name="создание плейлиста",
        )

    def on_upload_ugc(self, event=None):
        """Загрузить свои аудиофайлы в текущий открытый свой плейлист."""
        playlist = self._current_own_playlist()
        if playlist is None:
            self.busy("Выберите или откройте свой плейлист для загрузки файлов")
            return
        self.on_upload_ugc_playlist(playlist)

    def on_upload_ugc_playlist(self, playlist):
        """Выбрать файлы на диске и отправить их в указанный свой плейлист."""
        pl_title = getattr(playlist, "title", None) or "Плейлист"
        pl_kind = getattr(playlist, "kind", None)
        if pl_kind is None:
            self.busy("Не удалось определить идентификатор плейлиста")
            return
        wildcard = (
            "Аудиофайлы (*.mp3;*.flac;*.aac;*.m4a;*.ogg;*.wav)|"
            "*.mp3;*.flac;*.aac;*.m4a;*.ogg;*.wav|"
            "Все файлы (*.*)|*.*"
        )
        dlg = wx.FileDialog(
            self,
            "Загрузить свои треки в «%s»" % pl_title,
            wildcard=wildcard,
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST | wx.FD_MULTIPLE,
        )
        res = dlg.ShowModal()
        paths = list(dlg.GetPaths()) if res == wx.ID_OK else []
        dlg.Destroy()
        self._focus_track_list()
        if not paths:
            return
        total = len(paths)
        self.busy("Начинаю загрузку своих треков: %d" % total)
        self.notify("Начинаю загрузку своих треков в «%s»: %d" % (pl_title, total))

        def progress(text):
            self.busy(text)

        def worker(report):
            done = 0
            failures = []
            for idx, path in enumerate(paths, 1):
                fname = os.path.basename(path)
                prefix = "[%d/%d] %s — " % (idx, total, fname)
                try:
                    self.ym.upload_track_to_playlist(
                        pl_kind,
                        path,
                        on_status=lambda st, p=prefix: report(p + st),
                    )
                    done += 1
                except Exception as exc:
                    log.error(
                        "Загрузка своего трека «%s» не удалась:\n%s",
                        path,
                        debug.exception_details(exc),
                    )
                    failures.append((fname, str(exc)))
            return done, failures

        def ok(result):
            done, failures = result
            if failures:
                summary = "Загружено %d из %d, ошибок: %d" % (
                    done,
                    total,
                    len(failures),
                )
                self.busy(summary)
                details = "\n".join("%s — %s" % (fn, reason) for fn, reason in failures)
                wx.MessageBox(
                    "%s\n\n%s" % (summary, details),
                    APP_NAME,
                    wx.OK | wx.ICON_WARNING,
                )
            else:
                summary = "Загружено своих треков в «%s»: %d" % (pl_title, done)
                self.busy(summary)
                self.notify(summary)
            if (
                done
                and isinstance(self._current_page_item, SearchItem)
                and self._current_page_item.kind == "playlist"
                and str(getattr(self._current_page_item.obj, "kind", "")) == str(pl_kind)
            ):
                self._reload_current_page(focus=False)

        run_bg(
            worker,
            ok,
            self.error,
            name="загрузка своих треков",
            on_progress=progress,
        )

    def on_lyrics(self, event=None):
        """Показать текст выбранного или играющего трека в поле только для чтения."""
        track = self._lyrics_target_track()
        if track is None:
            self.busy("Трек не выбран")
            return
        artists, title = ymclient.track_title(track)
        line = "%s - %s" % (artists, title)
        self.busy("Получаю текст песни: %s..." % line)

        def ok(text):
            if not text:
                msg = "Текст песни не найден: %s" % title
                self.busy(msg)
                self.notify(msg)
                return
            self.busy("Готово")
            dlg = LyricsDialog(self, line, text)
            dlg.ShowModal()
            dlg.Destroy()
            self._focus_track_list()

        run_bg(
            lambda: self.ym.track_lyrics(track),
            ok,
            self.error,
            name="текст песни",
        )

    def _track_pages(self, track):
        """Исполнители и альбом трека, к которым можно перейти из меню."""
        if track is None:
            return [], None
        artists = [
            SearchItem("artist", artist)
            for artist in getattr(track, "artists", None) or []
            if getattr(artist, "id", None) and getattr(artist, "name", None)
        ]
        albums = [a for a in getattr(track, "albums", None) or [] if getattr(a, "id", None)]
        album = SearchItem(ymclient.album_kind(albums[0]), albums[0]) if albums else None
        return artists, album

    def on_list_context_menu(self, event):
        self.show_track_menu()

    # ── отмеченные треки ──
    def _refresh_marked(self):
        """Показать список отмеченных или скрыть его, когда отметок нет."""
        has_marked = bool(self._marked)
        selected = self.marked_list.GetSelection()
        self.marked_list.Freeze()
        self.marked_list.Set([display_line(track) for track in self._marked])
        self.marked_list.Thaw()
        if has_marked:
            if selected == wx.NOT_FOUND or selected >= len(self._marked):
                selected = len(self._marked) - 1
            self.marked_list.SetSelection(selected)
        caption = "Выбрано %d аудио" % len(self._marked)
        self.marked_label.SetLabel(caption)
        self.marked_list.SetName(caption)
        self.marked_label.Show(has_marked)
        self.marked_list.Show(has_marked)
        self.marked_btn.Show(has_marked)
        self.content_panel.Layout()

    def toggle_mark(self, track):
        """Отметить трек для массового скачивания или снять отметку."""
        key = track_key(track)
        for index, item in enumerate(self._marked):
            if track_key(item) == key:
                del self._marked[index]
                self._refresh_marked()
                return
        self._marked.append(track)
        self._refresh_marked()

    def mark_all_visible(self):
        """Добавить все треки текущего списка, пропуская уже отмеченные."""
        keys = set()
        for item in self._marked:
            keys.add(track_key(item))
        added = False
        for track in self.tracks:
            if isinstance(track, SearchItem):
                continue
            key = track_key(track)
            if key in keys:
                continue
            keys.add(key)
            self._marked.append(track)
            added = True
        if added:
            self._refresh_marked()
        log.info(
            "Отмечены все треки списка: в списке %d, отмечено теперь %d",
            len(self.tracks),
            len(self._marked),
        )

    def on_marked_key(self, event):
        """Delete убирает трек из списка выбранных."""
        if event.GetKeyCode() not in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE):
            event.Skip()
            return
        index = self.marked_list.GetSelection()
        if index == wx.NOT_FOUND or index >= len(self._marked):
            return
        del self._marked[index]
        self._refresh_marked()
        if self._marked:
            self.marked_list.SetSelection(min(index, len(self._marked) - 1))
            self.marked_list.SetFocus()
        else:
            self._focus_track_list()

    def on_download_marked(self, event):
        """Поставить отмеченные треки в очередь, не снимая отметки заранее."""
        if not self._marked:
            return
        self._focus_track_list()
        self.enqueue_download(list(self._marked))

    def _unmark_downloaded(self, track):
        """Снять отметку с трека, когда его файл уже записан."""
        key = track_key(track)
        if key is None:
            return
        kept = [item for item in self._marked if track_key(item) != key]
        if len(kept) == len(self._marked):
            return
        self._marked = kept
        self._refresh_marked()

    # ── меню ──
    def on_download(self, event):
        track, _ = self.selected_track()
        if not track:
            self.busy("Трек не выбран")
            return
        self.enqueue_download([track])

    @staticmethod
    def _queue_key(track):
        base = track_key(track)
        sub = getattr(track, "_download_subfolder", None)
        fname = getattr(track, "_download_filename", None)
        if sub or fname:
            return "%s|%s|%s" % (base, sub or "", fname or "")
        return base

    # ── очередь скачивания ──
    def enqueue_download(self, tracks):
        """Поставить треки в очередь, чтобы задачи не перебивали друг друга."""
        incoming = list(tracks)
        log.info(
            "Постановка в очередь: пришло %d треков, в очереди уже %d, скачивание идёт=%s",
            len(incoming),
            len(self._download_queue),
            self._download_active,
        )
        added = 0
        skipped = []
        for track in incoming:
            key = self._queue_key(track)
            if key in self._download_ids:
                skipped.append(key)
                continue
            self._download_ids.add(key)
            self._download_queue.append(track)
            self._download_total += 1
            added += 1
        if skipped:
            log.warning(
                "Пропущено повторов: %d, первые ключи: %r", len(skipped), skipped[:50]
            )
        log.info(
            "Добавлено в очередь: %d, всего в задании %d, длина очереди %d",
            added,
            self._download_total,
            len(self._download_queue),
        )
        if not added:
            self.busy("Этот трек уже в очереди")
            return
        if (
            not self._download_active
            and not self._download_waiting
            and not self._download_paused
        ):
            self._download_done = 0
            self._download_total = added
            self._download_errors = []
            self._download_other = 0
            self._last_token_check = 0
            self.download_progress.SetValue(0)
            self.download_progress.Show()
            self.content_panel.Layout()
            if added > 1:
                log.info(
                    "Перед большой очередью (%d треков) проверяю срок действия входа",
                    added,
                )
                self._report_queue("Проверяю вход перед загрузкой")
                self._download_waiting = True
                self._download_last_event = time.time()
                run_bg(
                    lambda: self.ym.refresh_if_needed(),
                    self._token_checked,
                    self._token_check_failed,
                    name="проверка входа перед очередью",
                )
            else:
                self._start_next_download()
        else:
            self._report_queue()

    def _token_checked(self, result):
        """Проверка входа перед очередью закончилась, можно начинать."""
        log.info("Проверка входа перед очередью: результат %r", result)
        self._start_next_download()

    def _token_check_failed(self, exc):
        """Проверить вход не удалось — всё равно пробуем качать."""
        log.error(
            "Проверка входа перед очередью не удалась, начинаю загрузку как есть:\n%s",
            debug.exception_details(exc),
        )
        self._start_next_download()

    def _report_queue(self, extra=""):
        text = "Скачано %d из %d" % (self._download_done, self._download_total)
        if self._download_other:
            text += ", в другом формате %d" % self._download_other
        if extra:
            text += ". " + extra
        self.busy(text)

    def _schedule_next_download(self, delay_ms=None):
        """Пауза между треками: Яндекс спокойнее относится к ровному темпу."""
        if self._download_paused:
            log.info(
                "Очередь на паузе, следующий трек не запускаю, осталось %d",
                len(self._download_queue),
            )
            return
        processed = self._download_done + len(self._download_errors)
        if (
            processed
            and processed % 300 == 0
            and processed != self._last_token_check
            and self._download_queue
        ):
            self._last_token_check = processed
            log.info("Обработано %d треков, проверяю срок действия входа", processed)
            self._download_waiting = True
            self._download_last_event = time.time()
            run_bg(
                lambda: self.ym.refresh_if_needed(margin=1800),
                self._token_checked,
                self._token_check_failed,
                name="контроль входа в очереди",
            )
            return
        delay = self._download_pause_ms if delay_ms is None else delay_ms
        if delay <= 0:
            self._start_next_download()
            return
        self._download_waiting = True
        self._download_last_event = time.time()
        log.debug("Пауза между треками %d мс", delay)
        wx.CallLater(delay, self._start_next_download)

    def _start_next_download(self):
        """Обёртка: любой обрыв цепочки очереди попадёт в журнал."""
        self._download_waiting = False
        try:
            self._start_next_download_inner()
        except Exception:
            log.critical(
                "Цепочка очереди оборвалась при подготовке трека:\n%s",
                traceback.format_exc(),
            )
            debug.dump_threads(log, "обрыв очереди скачивания")
            raise

    def _start_next_download_inner(self):
        if not self._download_queue:
            log.info(
                "Очередь пуста: скачано %d, ошибок %d, в задании было %d",
                self._download_done,
                len(self._download_errors),
                self._download_total,
            )
            self._finish_download_queue()
            return
        track = self._download_queue.pop(0)
        self._download_active = True
        self._download_started_at = time.time()
        self._download_last_event = time.time()
        base_folder = self.settings.get("download_dir") or config.DEFAULTS["download_dir"]
        subfolder = getattr(track, "_download_subfolder", None)
        folder = os.path.join(base_folder, subfolder) if subfolder else base_folder
        custom_filename = getattr(track, "_download_filename", None)
        quality = self.settings.get("download_quality") or ymclient.DEFAULT_QUALITY
        title = display_line(track)
        number = self._download_done + len(self._download_errors) + 1
        self._download_stage = "%d: %s" % (number, title)
        log.info("Трек %d из %d: %s", number, self._download_total, title)
        log.debug("Данные трека: %s", debug.describe_track(track))
        log.debug(
            "Папка %s, осталось в очереди %d, память %.1f МБ, потоков %d, "
            "дескрипторов %s, свободно на диске %.0f МБ",
            folder,
            len(self._download_queue),
            debug.memory_mb(),
            threading.active_count(),
            debug.open_files_count(),
            debug.disk_free_mb(folder),
        )
        if number % 50 == 0:
            debug.dump_threads(log, "контрольная точка каждые 50 треков")
        self.download_progress.SetValue(0)
        self._report_queue("Скачиваю: " + title)
        last_percent = [-1]

        def progress(value):
            percent, downloaded, total = value
            self._download_last_event = time.time()
            if percent >= last_percent[0] + 25 or percent >= 100:
                last_percent[0] = percent
                log.debug(
                    "Прогресс «%s»: %d%%, %d из %d байт", title, percent, downloaded, total
                )
            if total:
                self.download_progress.SetValue(max(0, min(100, percent)))
            else:
                self.download_progress.Pulse()

        def ok(result):
            note = ""
            if isinstance(result, tuple):
                _path = result[0]
                note = result[1] if len(result) > 1 else ""
            else:
                _path = result
            spent = time.time() - self._download_started_at
            size = -1
            try:
                size = os.path.getsize(_path)
            except Exception as size_error:
                log.debug("Размер файла не прочитан: %s", size_error)
            self._download_done += 1
            self._download_last_event = time.time()
            if not ymclient.file_matches_quality(_path, quality, track=track):
                self._download_other += 1
                log.info("Выбранного формата нет, сохранён другой: %s", _path)
            log.info(
                "Успех %d из %d за %.2f с, %d байт: %s",
                self._download_done,
                self._download_total,
                spent,
                size,
                _path,
            )
            self._download_ids.discard(self._queue_key(track))
            self._download_active = False
            self._unmark_downloaded(track)
            if note:
                self.notify("%s: %s" % (title, note))
            self._schedule_next_download()

        def err(exc):
            spent = time.time() - self._download_started_at
            log.error(
                "Сбой на треке «%s» через %.2f с:\n%s",
                title,
                spent,
                debug.exception_details(exc),
            )
            self._download_ids.discard(self._queue_key(track))
            self._download_active = False
            self._download_last_event = time.time()
            if isinstance(exc, ymclient.AuthExpiredError):
                self._pause_queue_for_auth(track, exc)
                return
            reason = ymclient.failure_reason(exc)
            self._download_errors.append((track, title, reason))
            if isinstance(exc, ymclient.TrackUnavailableError):
                # Трек отсеян по своим же флагам: ждать нечего, идём дальше сразу.
                self._schedule_next_download(delay_ms=0)
                return
            self._schedule_next_download()

        run_bg(
            lambda report: self.ym.download(
                track,
                folder,
                quality=quality,
                on_progress=lambda downloaded, total: report(
                    (
                        int(downloaded * 100 / total) if total else 0,
                        downloaded,
                        total,
                    )
                ),
                filename=custom_filename,
            ),
            ok,
            err,
            name="скачивание",
            on_progress=progress,
        )

    def _pause_queue_for_auth(self, track, exc):
        """Вход протух: очередь не выбрасываем, а ставим на паузу.

        Трек возвращается в начало очереди, поэтому после входа загрузка
        продолжается ровно с того места, где остановилась.
        """
        self._download_paused = True
        self._download_active = False
        self._download_queue.insert(0, track)
        self._download_ids.add(self._queue_key(track))
        log.error(
            "Очередь на паузе из-за входа: осталось %d треков, скачано %d, ошибок %d:\n%s",
            len(self._download_queue),
            self._download_done,
            len(self._download_errors),
            debug.exception_details(exc),
        )
        self.mi_resume.Enable(True)
        # Никаких модальных окон из потока загрузки: только строка состояния
        # и запись в журнал, чтобы человек не отвлекался на вопросы.
        self._report_queue(
            "Пауза: вход истёк. Меню Приложение, Сменить аккаунт, потом "
            "Контент, Возобновить загрузку. В очереди %d"
            % len(self._download_queue)
        )

    def on_resume_download(self, event=None):
        """Продолжить загрузку после паузы."""
        if not self._download_queue:
            log.info("Возобновлять нечего: очередь пуста")
            self.busy("Возобновлять нечего: очередь пуста")
            self.mi_resume.Enable(False)
            return
        self.resume_download_queue()

    def resume_download_queue(self):
        """Снять паузу и продолжить с того трека, на котором остановились."""
        log.info(
            "Возобновляю очередь: осталось %d треков, скачано %d из %d, ошибок %d",
            len(self._download_queue),
            self._download_done,
            self._download_total,
            len(self._download_errors),
        )
        self._download_paused = False
        self.mi_resume.Enable(False)
        self.download_progress.SetValue(0)
        self.download_progress.Show()
        self.content_panel.Layout()
        self._report_queue("Продолжаю загрузку")
        self._download_last_event = time.time()
        self._schedule_next_download(delay_ms=0)

    def on_retry_failed(self, event=None):
        """Поставить в очередь только те треки, что не прошли в прошлый раз."""
        if not self._failed_tracks:
            log.info("Повторять нечего: список пропущенных пуст")
            self.busy("Повторять нечего: пропущенных треков нет")
            self.mi_retry.Enable(False)
            return
        tracks = [item[0] for item in self._failed_tracks if item[0] is not None]
        log.info("Повторяю пропущенные треки: %d", len(tracks))
        self._failed_tracks = []
        self.mi_retry.Enable(False)
        if not tracks:
            self.busy("Повторять нечего: треки недоступны")
            return
        self.enqueue_download(tracks)

    def on_settings(self, event=None):
        """Окно настроек: качество, уведомления, журнал, трей и пауза между загрузками."""
        dialog = SettingsDialog(self, self.settings)
        if dialog.ShowModal() == wx.ID_OK:
            self.settings["play_quality"] = dialog.chosen_play_quality()
            self.settings["download_quality"] = dialog.chosen_download_quality()
            self.settings["notification_mode"] = dialog.chosen_notification_mode()
            level = dialog.chosen_level()
            self.settings["log_level"] = level
            self.settings["tray_on_close"] = dialog.chosen_tray()
            self._download_pause_ms = dialog.chosen_pause()
            self.settings["download_pause_ms"] = self._download_pause_ms
            less_ai = dialog.chosen_less_ai()
            previous_ai = bool(self.settings.get("less_ai_content", False))
            self.settings["less_ai_content"] = less_ai
            config.save(self.settings)
            debug.set_level(level)
            self.busy("Журналирование: %s" % debug.level_title(level))
            if less_ai != previous_ai:
                self._apply_less_ai(less_ai)
        dialog.Destroy()

    def _apply_less_ai(self, enabled):
        """Отправить настройку «Меньше ИИ-контента» в аккаунт Яндекса."""
        self.busy("Сохраняю настройку ИИ-контента...")

        def ok(_result):
            if enabled:
                message = "Меньше ИИ-контента включено"
            else:
                message = "Меньше ИИ-контента выключено"
            self.busy(message)
            self.notify(message)

        def fail(exc):
            self.settings["less_ai_content"] = not enabled
            config.save(self.settings)
            self.error(exc)

        run_bg(
            lambda: self.ym.set_less_ai_content(enabled),
            ok,
            fail,
            name="настройка ИИ-контента",
        )

    def _on_log_flush(self, path, reason, count):
        """Буфер журнала лёг на диск: сообщить об этом в окне."""
        wx.CallAfter(self._show_log_flush_dialog, path, reason, count)

    def _show_log_flush_dialog(self, path, reason, count):
        if self._log_dialog_open:
            log.debug("Окно о сохранении журнала уже открыто, второе не показываю")
            return
        self._log_dialog_open = True
        try:
            dialog = wx.MessageDialog(
                self,
                "В приложении произошла ошибка.\n"
                "Журнал сохранён в папке logs:\n%s\n"
                "Отправьте файлы из этой папки разработчику." % path,
                APP_NAME,
                wx.YES_NO | wx.ICON_ERROR,
            )
            try:
                dialog.SetYesNoLabels("Открыть папку с журналом", "Закрыть")
            except Exception:
                log.debug("Подписи кнопок не изменились, остаются стандартные")
            answer = dialog.ShowModal()
            dialog.Destroy()
            if answer == wx.ID_YES:
                self.open_log_folder()
        finally:
            self._log_dialog_open = False

    def open_log_folder(self):
        """Открыть папку logs в проводнике."""
        folder = debug.logs_dir()
        log.info("Открываю папку журнала: %s", folder)
        try:
            if os.name == "nt":
                os.startfile(folder)
            else:
                webbrowser.open("file://" + folder)
        except Exception:
            log.error("Папку открыть не удалось:\n%s", traceback.format_exc())

    def _finish_download_queue(self):
        log.info(
            "Задание завершено: скачано %d из %d, ошибок %d, память %.1f МБ, "
            "программа работает %.0f с",
            self._download_done,
            self._download_total,
            len(self._download_errors),
            debug.memory_mb(),
            debug.uptime(),
        )
        for index, item in enumerate(self._download_errors, 1):
            log.error("Ошибка %d: %s — %s", index, item[1], item[2])
        self._download_active = False
        self._download_paused = False
        self._download_waiting = False
        self._last_token_check = 0
        self._download_stage = ""
        self.mi_resume.Enable(False)
        self.download_progress.Hide()
        self.download_progress.SetValue(0)
        self.content_panel.Layout()
        done = self._download_done
        total = self._download_total
        errors = list(self._download_errors)
        other = getattr(self, "_download_other", 0)
        other_text = ", в другом формате %d" % other if other else ""
        self._download_other = 0
        self._download_done = 0
        self._download_total = 0
        self._download_errors = []
        self._download_other = 0
        self._download_ids = set()
        if not done and not errors:
            return
        if errors:
            self._failed_tracks = list(errors)
            self.mi_retry.Enable(True)
            self.busy(
                "Готово: %d из %d, не удалось %d%s" % (done, total, len(errors), other_text)
            )
            if total == 1 and len(errors) == 1:
                # Качали один трек: короткое окно с причиной, а не отчёт.
                _track, title, reason = errors[0]
                dialog = SingleFailDialog(self, title, reason)
                dialog.ShowModal()
                dialog.Destroy()
                self._focus_track_list()
                return
            dialog = QueueReportDialog(self, done, total, errors)
            answer = dialog.ShowModal()
            dialog.Destroy()
            if answer == QueueReportDialog.RETRY:
                self.on_retry_failed()
            return
        self._failed_tracks = []
        self.mi_retry.Enable(False)
        self.busy("Скачано %d из %d%s" % (done, total, other_text))
        self.notify("Загрузка завершена: %d из %d%s" % (done, total, other_text))

    # ── отладка ──
    def on_debug_timer(self, event=None):
        """Каждые десять секунд записывать состояние очереди и процесса."""
        try:
            idle = (
                time.time() - self._download_last_event
                if self._download_last_event
                else 0.0
            )
            log.debug(
                "Состояние: очередь %d, активна=%s, скачано %d из %d, ошибок %d, "
                "тишина %.1f с, шаг «%s», память %.1f МБ, потоков %d, дескрипторов %s",
                len(self._download_queue),
                self._download_active,
                self._download_done,
                self._download_total,
                len(self._download_errors),
                idle,
                self._download_stage,
                debug.memory_mb(),
                threading.active_count(),
                debug.open_files_count(),
            )
            if self._download_active and idle > 120:
                log.error("Скачивание молчит %.0f с, снимаю состояние потоков", idle)
                debug.dump_threads(log, "зависание скачивания")
            if self._download_paused and self._download_queue:
                log.info(
                    "Очередь на паузе из-за входа: ждёт возобновления, %d треков",
                    len(self._download_queue),
                )
            elif (
                not self._download_active
                and not self._download_waiting
                and self._download_queue
            ):
                log.error(
                    "Очередь не пуста (%d треков), но скачивание не идёт: цепочка оборвана",
                    len(self._download_queue),
                )
                debug.dump_threads(log, "очередь остановилась сама")
                log.warning("Пробую сдвинуть очередь сам")
                self._schedule_next_download(delay_ms=0)
        except Exception:
            log.critical("Сбой сторожевого таймера:\n%s", traceback.format_exc())

    def on_open_log(self, event=None):
        """Открыть папку с журналом, чтобы файл было проще отправить."""
        self.open_log_folder()
        self.busy("Журнал: %s" % debug.log_path())

    def on_dump_state(self, event=None):
        """Записать в журнал полный снимок состояния программы."""
        debug.log_environment({"Текущий раздел": self._section()})
        debug.dump_threads(log, "снимок по команде пользователя")
        log.info(
            "Списки: показано %d, лайков %d, отмечено %d, очередь %d, активна=%s",
            len(self.tracks),
            len(self.liked_tracks),
            len(self._marked),
            len(self._download_queue),
            self._download_active,
        )
        written = debug.flush_buffer("снимок по команде пользователя")
        log.info("Из памяти в журнал записано подробных записей: %d", written)
        self.busy("Снимок состояния записан в журнал")

    # ── протухший токен ──
    def handle_auth_error(self, exc):
        """Если Яндекс ответил 401 — предложить войти заново без перезапуска."""
        if not ymclient.is_auth_error(exc):
            return False
        log.error("Похоже на протухший вход:\n%s", debug.exception_details(exc))
        # Окно с вопросом убрано: сообщаем строкой состояния, вход человек
        # обновляет сам через меню Приложение, пункт Сменить аккаунт.
        self.busy(
            "Вход истёк. Меню Приложение, Сменить аккаунт, затем повторите действие"
        )
        return True

    def relogin(self):
        """Пройти вход заново и продолжить работу в том же окне."""
        token, refresh_token, expires_in = ask_login(self)
        if not token:
            self.busy("Вход отменён")
            return False
        try:
            self.ym = ymclient.YM(token)
        except Exception as exc:
            wx.MessageBox("Не удалось войти: %s" % exc, APP_NAME, wx.OK | wx.ICON_ERROR)
            return False
        store_tokens(token, refresh_token, expires_in)
        self._stream_cache = {}
        self._liked_ids_loaded = False
        self._liked_track_ids = set()
        self._liked_album_ids = set()
        self._liked_artist_ids = set()
        self._liked_playlist_ids = set()
        self._disliked_track_ids = set()
        self._disliked_artist_ids = set()
        self._removed_likes = []
        self._own_playlists = []
        account = self.ym.account_name or ""
        self.SetTitle("%s (%s)" % (APP_TITLE, account) if account else APP_TITLE)
        self.busy("Вход обновлён")
        self._section_cache = {}
        self._load_initial_account_state()
        if self._section() == SEC_LIKED:
            self.show_liked_root(focus=False)
        elif self._section() == SEC_DISLIKES:
            self.show_dislikes_root(focus=False)
        elif self._section() == SEC_RECOMMEND:
            self.load_recommendations(focus=False)
        elif self._section() == SEC_CHART:
            self.show_charts_root(focus=False)
        return True

    def on_choose_folder(self, event):
        # Открываем в текущей папке скачивания, иначе Windows подставит
        # последнюю папку, выбранную любой программой на том же python.exe.
        folder = self.settings.get("download_dir") or config.DEFAULTS["download_dir"]
        while folder and not os.path.isdir(folder):
            parent = os.path.dirname(folder)
            folder = parent if parent != folder else ""
        dlg = wx.DirDialog(self, "Папка для скачивания", defaultPath=folder or config.APP_DIR)
        if dlg.ShowModal() == wx.ID_OK:
            self.settings["download_dir"] = dlg.GetPath()
            config.save(self.settings)
        dlg.Destroy()

    def on_logout(self, event):
        # Старый вход не трогаем, пока новый не прошёл: новый перезапишет файлы сам.
        if self.relogin():
            return
        self.busy("Вход отменён, остался прежний аккаунт")

    # ── сведения о треке ──
    def on_track_info(self, event=None):
        """Показать всё, что известно о выбранном треке."""
        track, _index = self.selected_track()
        if not track:
            self.busy("Трек не выбран")
            return
        self._open_track_info(track)

    def _open_track_info(self, track):
        """Сведения по конкретному треку, откуда бы его ни передали."""
        title = display_line(track)
        log.info("Запрошены сведения о треке: %s", title)
        self.busy("Получаю сведения: %s" % title)
        liked = self._is_liked(track)
        path = self._track_file_path(track)

        def ok(meta):
            self.busy("Готово")
            self._show_track_info(track, meta, liked, path)

        def err(exc):
            log.error(
                "Сведения о треке не получены:\n%s", debug.exception_details(exc)
            )
            self.busy("Сведения получены не полностью")
            self._show_track_info(track, {"error": str(exc)}, liked, path)

        run_bg(lambda: self.ym.track_info(track), ok, err, name="сведения о треке")

    def _track_file_path(self, track):
        """Путь к уже скачанному файлу этого трека, если он есть."""
        folder = self.settings.get("download_dir") or config.DEFAULTS["download_dir"]
        artists, title = ymclient.track_title(track)
        base = ymclient.safe_filename("%s - %s" % (artists, title))
        names = []
        for ext in ymclient.AUDIO_EXTENSIONS:
            names.append(base + ext)
        try:
            present = os.listdir(folder)
        except Exception:
            return ""
        pattern = re.compile(
            r"^%s(?: \(\d+\))?(%s)$"
            % (re.escape(base), "|".join(re.escape(e) for e in ymclient.AUDIO_EXTENSIONS)),
            re.IGNORECASE,
        )
        exact = [n for n in present if n in names]
        found = exact or sorted(n for n in present if pattern.match(n))
        return os.path.join(folder, found[0]) if found else ""

    def _show_track_info(self, track, meta, liked, path):
        text = build_track_info_text(track, meta, liked, path)
        log.debug("Сведения о треке:\n%s", text)
        dialog = TrackInfoDialog(self, text)
        dialog.ShowModal()
        dialog.Destroy()
        self._focus_track_list()

    # ── трей ──
    def _ensure_tray(self):
        if self._tray is None:
            try:
                self._tray = TrayIcon(self)
            except Exception:
                log.error("Значок в трее не создан:\n%s", traceback.format_exc())
        return self._tray

    def _update_tray(self, text):
        if self._tray is not None:
            self._tray.update_icon(text)

    def minimize_to_tray(self):
        """Спрятать окно в область уведомлений."""
        if self._ensure_tray() is None:
            self.Iconize(True)
            return
        log.info("Сворачиваю окно в трей")
        self._update_tray(self.now.GetLabel() or APP_NAME)
        if self.IsIconized():
            self.Iconize(False)
        self.Hide()

    def restore_from_tray(self):
        """Вернуть окно из трея и отдать фокус списку треков."""
        log.info("Разворачиваю окно из трея")
        self.Show()
        if self.IsIconized():
            self.Iconize(False)
        self.Raise()
        wx.CallAfter(self._focus_track_list)

    def on_iconize(self, event):
        """Кнопка свёртывания прячет окно в трей, если так задано в настройках."""
        if event.IsIconized() and self.settings.get("tray_on_close", False):
            wx.CallAfter(self.minimize_to_tray)
        event.Skip()

    def on_exit(self, event=None):
        """Выход из программы, даже если включено сворачивание в трей."""
        self._force_exit = True
        self.Close()

    # ── мультимедийные клавиши ──
    def _start_media_panel(self):
        """Подключиться к медиапанели Windows; при неудаче вернуть False."""
        if getattr(self, "_panel", None) is not None:
            return True
        try:
            from app_modules import smtc

            def later(handler):
                return lambda: wx.CallAfter(_ui_call(handler, "медиапанель"))

            self._panel = smtc.MediaPanel(
                later(self.on_media_play),
                later(self.on_media_stop),
                later(self.on_media_next),
                later(self.on_media_prev),
            )
        except Exception as exc:
            self._panel = None
            log.warning(
                "Медиапанель Windows недоступна, медиаклавиши не работают:\n%s",
                debug.exception_details(exc),
            )
            return False
        return True

    def _stop_media_panel(self):
        panel = getattr(self, "_panel", None)
        self._panel = None
        if panel is not None:
            panel.close()

    def _panel_state(self, state, track=None):
        """Сообщить медиапанели, что играет и в каком состоянии."""
        panel = getattr(self, "_panel", None)
        if panel is None:
            return
        if track is not None:
            artists, title = ymclient.track_title(track)
            panel.set_track(artists, title)
        panel.set_state(state)

    def _register_media_keys(self):
        """Медиаклавиши работают только через медиапанель Windows."""
        if self._start_media_panel():
            if self.current_track is not None:
                self._panel_state("playing", self.current_track)
            return
        self.busy("Медиаклавиши недоступны: медиапанель Windows не подключилась")

    def on_media_play(self, event=None):
        log.debug("Мультимедийная клавиша: воспроизведение или пауза")
        if not self.player:
            return
        if self.current_track is None:
            self.play_selected()
            return
        if getattr(self, "_media_stopped", False):
            self._media_stopped = False
            index = self._current_position()
            if index >= 0:
                self.play_index(index)
            else:
                self.play_selected()
            return
        paused = self.player.toggle_pause()
        self._panel_state("paused" if paused else "playing")
        self.busy("Пауза" if paused else "Воспроизведение")

    def on_media_stop(self, event=None):
        log.debug("Мультимедийная клавиша: стоп")
        if not self.player:
            return
        self._play_finished()
        self.player.stop()
        self._media_stopped = True
        self._panel_state("stopped")
        self.now.SetLabel("Ничего не играет")
        self._update_tray(APP_NAME)
        self.busy("Остановлено")

    def on_media_next(self, event=None):
        log.debug("Мультимедийная клавиша: следующий трек")
        self.go_next()

    def on_media_prev(self, event=None):
        log.debug("Мультимедийная клавиша: предыдущий трек")
        self.go_prev()

    def on_keys(self, event):
        text = (
            "Enter — воспроизвести или открыть выбранный пункт\n"
            "Escape — пауза и продолжение\n"
            "Ctrl со стрелками влево и вправо — перемотка на 2 секунды\n"
            "Ctrl со стрелками вверх и вниз — громкость\n"
            "Shift со стрелками влево и вправо — предыдущий и следующий трек\n"
            "Ctrl+X — играть сначала\n"
            "Ctrl+Alt+R — повтор трека\n"
            "Ctrl+Alt+S — режим перемешивания\n"
            "Ctrl+Alt+W — режим случайный трек\n"
            "Ctrl+Пробел — скачать трек\n"
            "Shift+Enter — добавить в Мне нравится\n"
            "Delete в разделах «Мне нравится» и «Дизлайки» — убрать из списка\n"
            "Ctrl+Z — вернуть последний снятый лайк\n"
            "Ctrl+N — создать плейлист\n"
            "Ctrl+L — показать текст песни\n"
            "Пробел — отметить или снять отметку с трека\n"
            "Shift+Пробел — отметить все треки списка\n"
            "Delete в списке выбранных — убрать трек из отмеченных\n"
            "Ctrl+F — перейти в поле поиска\n"
            "Enter на подразделе, альбоме, исполнителе, плейлисте, подкасте, книге или чарте — открыть\n"
            "Backspace — назад на предыдущий уровень списка\n"
            "Alt+Enter — сведения о треке\n"
            "Shift+Escape — свернуть окно в трей\n"
            "Стрелки вверх и вниз в поле «Устройство вывода» — переключить звук\n"
            "F8 — настройки\n"
            "F5 — обновить список\n"
            "Shift+F10 или клавиша контекстного меню — действия над треком или элементом\n"
            "Мультимедийные клавиши работают и при свёрнутом окне"
        )
        wx.MessageBox(text, "Горячие клавиши")

    def on_about(self, event):
        wx.MessageBox(
            "%s\nПортативный клиент Яндекс Музыки.\n"
            "Выбор устройства вывода звука добавлен 21.09.2026.\nАккаунт: %s"
            % (APP_TITLE, self.ym.account_name),
            APP_TITLE,
        )

    def on_close(self, event):
        if (
            not self._force_exit
            and self.settings.get("tray_on_close", False)
            and event.CanVeto()
        ):
            log.info("Закрытие окна свёрнуто в трей по настройке")
            event.Veto()
            self.minimize_to_tray()
            return
        APP_CLOSING.set()
        self._stop_media_panel()
        if self._tray is not None:
            try:
                self._tray.RemoveIcon()
                self._tray.Destroy()
            except Exception:
                log.debug("Значок трея не убран:\n%s", traceback.format_exc())
            self._tray = None
        if self.player:
            self.player.shutdown()
        config.save(self.settings)
        event.Skip()


def startup_refresh():
    """При старте обновить протухший токен по сохранённому refresh."""
    refresh_token = config.read_refresh().get("refresh_token")
    if not refresh_token:
        log.info("Refresh при старте недоступен")
        return None
    try:
        fresh = ymclient.refresh_access_token(refresh_token)
    except Exception as exc:
        log.error("Refresh при старте не удался:\n%s", debug.exception_details(exc))
        return None
    token = (fresh or {}).get("access_token")
    if not token:
        return None
    store_tokens(token, fresh.get("refresh_token") or refresh_token, fresh.get("expires_in"))
    log.info("Токен обновлён при старте")
    return token


def ensure_libmpv(parent=None):
    """Проверить, что библиотека воспроизведения лежит рядом с программой."""
    if os.path.isfile(config.LIBMPV_PATH):
        return True
    wx.MessageBox(
        "Не найден файл libmpv-2.dll в папке data рядом с программой. "
        "Положите библиотеку в эту папку и запустите программу заново.",
        APP_NAME,
        wx.OK | wx.ICON_ERROR,
    )
    return False


def main():
    # Вторая копия ничего не открывает и не пишет в журнал: только будит первую.
    if not single_instance.acquire():
        return
    forced_debug = "--debug" in sys.argv
    debug.setup("full" if forced_debug else None)
    debug.install_hooks()
    app = wx.App(False)
    try:
        wx.Log.SetVerbose(True)
        wx.Log.SetLogLevel(wx.LOG_Debug)
    except Exception:
        log.debug("Подробный журнал wx недоступен:\n%s", traceback.format_exc())
    log.info("Проверяю библиотеку воспроизведения: %s", config.LIBMPV_PATH)
    if not ensure_libmpv():
        log.error("Файл libmpv-2.dll не найден, выход")
        return

    settings = config.load()
    if forced_debug:
        log.info("Запуск с ключом --debug: уровень журнала «Полный»")
    else:
        debug.set_level(settings.get("log_level", "normal"))
    debug.log_environment()
    token = config.read_token()
    log.info("Настройки: %r", settings)
    log.info("Токен: %s", "найден" if token else "не найден")
    ym = None

    while ym is None:
        if not token:
            token, refresh_token, expires_in = ask_login(None)
            if not token:
                return
            store_tokens(token, refresh_token, expires_in)
        try:
            ym = ymclient.YM(token)
        except Exception as exc:
            log.error("Вход не удался:\n%s", debug.exception_details(exc))
            if ymclient.is_auth_error(exc):
                fresh = startup_refresh()
                if fresh:
                    token = fresh
                    continue
                wx.MessageBox(
                    "Вход устарел, войдите заново.", APP_NAME, wx.OK | wx.ICON_ERROR
                )
                config.clear_token()
                token = None
                continue
            answer = wx.MessageBox(
                "Не удалось подключиться к Яндекс Музыке: %s\n\n"
                "Сохранённый вход не тронут. Повторить попытку?" % exc,
                APP_NAME,
                wx.YES_NO | wx.ICON_ERROR,
            )
            if answer != wx.YES:
                return

    frame = MainFrame(ym, settings)

    def activate():
        if not frame:
            return  # окно уже закрывается
        log.info("Запущена вторая копия, разворачиваю окно")
        frame.restore_from_tray()
        single_instance.bring_to_front(frame.GetHandle())

    single_instance.set_handler(lambda: wx.CallAfter(activate))
    frame.Raise()
    wx.CallAfter(frame._focus_track_list)
    log.info("Вхожу в главный цикл окна")
    try:
        app.MainLoop()
    except Exception:
        log.critical("Главный цикл упал:\n%s", traceback.format_exc())
        raise
    finally:
        log.info("Главный цикл завершён, программа работала %.0f с", debug.uptime())
        logging.shutdown()


if __name__ == "__main__":
    main()
