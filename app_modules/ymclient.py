# -*- coding: utf-8 -*-
"""Работа с Яндекс Музыкой."""
import os
import re
import threading
import time

import requests
from yandex_music import Client
from yandex_music.exceptions import YandexMusicError
from yandex_music.utils.request import Request

from . import config
from . import debug
from . import mp4flac

log = debug.get_logger("ymclient")

BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

DEVICE_NAME = "YamuPlay"

# «Моя волна» — личная станция пользователя, одна и та же у всех.
# Персональные подборки по документации библиотеки: Плейлист дня, Тайник,
# Премьера, Дежавю, Плейлист с Алисой.
PERSONAL_PLAYLISTS = ("daily", "missedLikes", "recentTracks", "neverHeard", "origin")
WAVE_STATION = "user:onyourwave"

CLIENT_ID = "23cabbbdc6cd418abb4b39c32c41195d"
CLIENT_SECRET = "53bc75238f0c4d08a118e51fe9203300"
OAUTH_TOKEN_URL = "https://oauth.yandex.ru/token"
AUTH_URL = (
    "https://oauth.yandex.ru/authorize?response_type=token&client_id=" + CLIENT_ID
)


def wave_track_id(track):
    """Трек для сессии радио: «id:альбом», если альбом известен."""
    if not hasattr(track, "id"):
        return str(track)
    tid = str(getattr(track, "id", "") or "")
    if ":" in tid:
        return tid
    albums = getattr(track, "albums", None) or []
    album = getattr(albums[0], "id", None) if albums else None
    return "%s:%s" % (tid, album) if album else tid


class AuthExpiredError(RuntimeError):
    """Вход действительно протух, и обновить его молча не получилось."""


class DownloadCancelled(RuntimeError):
    """Скачивание остановлено самой программой, повторять не нужно."""


class TrackUnavailableError(RuntimeError):
    """Трека нет в каталоге или у аккаунта нет на него прав.

    Такой трек пропускается сразу: ни одного запроса и ни одной паузы.
    """

    def __init__(self, reason, code=None):
        RuntimeError.__init__(self, reason)
        self.reason = reason
        self.code = code


class TrackDeniedError(RuntimeError):
    """Яндекс отказал по конкретному треку, хотя вход живой.

    Библиотека отдаёт 401 и 403 одним исключением, поэтому отличить
    протухший вход от запрета на трек можно только проверкой аккаунта.
    """

    def __init__(self, reason, code=None):
        RuntimeError.__init__(self, reason)
        self.reason = reason
        self.code = code


class NoLinkError(RuntimeError):
    """Яндекс не дал ни одного варианта файла для трека."""


# Отказы, которые касаются одного трека, а не программы или входа.
TRACK_LEVEL_ERRORS = (TrackUnavailableError, TrackDeniedError, NoLinkError)


def short_track_error(exc):
    """Короткая причина отказа по треку для строки состояния."""
    if isinstance(exc, TrackDeniedError):
        return "нет прав на трек"
    if isinstance(exc, TrackUnavailableError):
        return str(getattr(exc, "reason", exc))
    return "Яндекс не дал ссылку"


def refresh_access_token(refresh_token):
    """Получить новый access_token по refresh_token без участия пользователя."""
    started = time.time()
    log.info("Обновляю токен по refresh_token, его длина %d", len(refresh_token or ""))
    response = requests.post(
        OAUTH_TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
        },
        timeout=(15, 30),
    )
    log.debug(
        "Ответ OAuth: %s %s, заголовки: %r",
        response.status_code,
        getattr(response, "reason", ""),
        dict(response.headers),
    )
    if response.status_code != 200:
        log.error(
            "OAuth отказал за %.2f с: код %s, тело: %s",
            time.time() - started,
            response.status_code,
            (response.text or "")[:500],
        )
        raise RuntimeError(
            "OAuth ответил %s: %s" % (response.status_code, (response.text or "")[:200])
        )
    data = response.json()
    log.info(
        "Новый токен получен за %.2f с: длина %d, срок жизни %s с, новый refresh=%s",
        time.time() - started,
        len(data.get("access_token") or ""),
        data.get("expires_in"),
        bool(data.get("refresh_token")),
    )
    return data


def extract_token(text):
    """Вытаскивает токен из вставленного адреса или из голого токена."""
    text = (text or "").strip()
    if not text:
        return None
    found = re.search(r"access_token=([A-Za-z0-9_\-]+)", text)
    if found:
        return found.group(1)
    if re.fullmatch(r"[A-Za-z0-9_\-]{20,}", text):
        return text
    return None


class CaptchaError(YandexMusicError):
    """Защита Яндекса от роботов ответила 403 с капчей вместо данных.

    Это не отказ по треку и не протухший вход: после паузы запрос проходит.
    """


class YandexBusyError(RuntimeError):
    """Капча не отпустила и после нескольких пауз."""


# Паузы перед повтором запроса, на который защита Яндекса ответила капчей.
CAPTCHA_PAUSES = (2, 4, 8, 15)


class SessionRequest(Request):
    """Запросы библиотеки через одно постоянное соединение с куками.

    Библиотека открывает новое соединение на каждый запрос и выбрасывает
    куку защиты от роботов, которую Яндекс выдаёт в ответе. Без неё запросы
    похожи на робота, и Яндекс время от времени отвечает капчей.
    """

    def __init__(self, *args, **kwargs):
        Request.__init__(self, *args, **kwargs)
        self._session = requests.Session()

    def _request_wrapper(self, *args, **kwargs):
        from yandex_music.exceptions import NetworkError, TimedOutError

        kwargs = self._prepare_kwargs(kwargs)
        try:
            resp = self._session.request(*args, **kwargs)
        except requests.Timeout as exc:
            raise TimedOutError from exc
        except requests.RequestException as exc:
            raise NetworkError(exc) from exc
        if resp.status_code == 403 and resp.headers.get("X-Yandex-Captcha"):
            log.warning(
                "Защита Яндекса ответила капчей на %s %s",
                args[0] if args else "?",
                (args[1] if len(args) > 1 else "?").split("?")[0],
            )
            raise CaptchaError("Яндекс ответил капчей")
        if not 200 <= resp.status_code < 300:
            self._handle_error_response(resp.status_code, resp.content)
        return resp.content


def new_client(token=None):
    """Клиент Яндекс Музыки с постоянным соединением и куками."""
    return Client(token, request=SessionRequest())


def init_client(token):
    """Создать клиент и войти, переждав капчу, если она выпала."""
    for pause in (0,) + CAPTCHA_PAUSES:
        time.sleep(pause)
        try:
            return new_client(token).init()
        except CaptchaError:
            log.warning("Вход: капча, жду и пробую снова")
    raise YandexBusyError("Яндекс временно ограничил запросы, попробуй через минуту")


def device_login(on_code, should_cancel=None, timeout=None):
    """Вход по коду устройства (OAuth Device Flow).

    Не зависит от регионального домена, поэтому подходит любому аккаунту:
    ru, kz, by, uz и прочим. Метод блокирующий, вызывать только из потока.

    on_code получает объект DeviceCode с полями user_code, verification_url,
    expires_in и interval. Возвращается объект OAuthToken с access_token,
    refresh_token и expires_in.
    """
    client = new_client()
    return client.device_auth(
        on_code=on_code,
        should_cancel=should_cancel,
        timeout=timeout,
        device_name=DEVICE_NAME,
    )


# Код ответа ищем только рядом со словами про HTTP, а не любые цифры в тексте:
# иначе номер трека или адрес с 401 внутри принимался за протухший вход.
_HTTP_CODE = re.compile(
    r"(?:http|status|status_code|code|error|ошибка|код)\W{0,3}(?:code\W{0,3})?"
    r"(401|403|429|5\d\d)\b"
)


def is_auth_error(exc):
    """Похожа ли ошибка на протухший или отозванный токен."""
    if exc is None:
        return False
    if isinstance(exc, AuthExpiredError):
        return True
    name = type(exc).__name__.lower()
    if "unauthorized" in name:
        return True
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "status_code", None) in (401, 403):
        return True
    text = str(exc).lower()
    if _HTTP_CODE.search(text) and _HTTP_CODE.search(text).group(1) in ("401", "403"):
        return True
    markers = (
        "unauthorized",
        "invalid token",
        "token expired",
        "expired_token",
        "неверный токен",
        "токен истёк",
        "токен истек",
    )
    return any(marker in text for marker in markers)


def is_throttle_error(exc):
    """Похожа ли ошибка на ограничение скорости или временный сбой сервера."""
    if exc is None:
        return False
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    if code == 429 or (code is not None and 500 <= int(code) <= 599):
        return True
    text = str(exc).lower()
    found = _HTTP_CODE.search(text)
    if found and (found.group(1) == "429" or found.group(1).startswith("5")):
        return True
    markers = (
        "too many requests",
        "rate limit",
        "bad gateway",
        "service unavailable",
        "gateway timeout",
        "temporarily",
    )
    return any(marker in text for marker in markers)


def is_network_error(exc):
    """Обрыв связи или таймаут: повторить стоит."""
    return isinstance(
        exc,
        (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.ChunkedEncodingError,
        ),
    )


# Коды из поля error у трека. Всё, чего тут нет, показываем как есть.
TRACK_ERROR_REASONS = {
    "no-rights": "нет прав на трек",
    "not-found": "трека нет в каталоге",
    "no-rights-for-region": "недоступен в регионе",
    "unavailable-for-region": "недоступен в регионе",
    "unavailable": "трек недоступен",
    "blocked": "трек заблокирован правообладателем",
}


def unavailable_reason(track):
    """Почему трек нельзя скачать, по флагам самого трека, без запросов.

    Возвращает готовую причину или None, если препятствий не видно.
    """
    code = (getattr(track, "error", None) or "").strip().lower()
    available = getattr(track, "available", True)
    if code:
        return TRACK_ERROR_REASONS.get(code, "Яндекс пометил трек: %s" % code), code
    if available is False:
        if getattr(track, "available_for_premium_users", False):
            return "нужна подписка Плюс", "premium-only"
        if getattr(track, "regions", None):
            return (
                "недоступен в регионе, разрешены: %s"
                % ", ".join(str(region) for region in track.regions),
                "region",
            )
        return "трек недоступен", "unavailable"
    return None, None


def failure_reason(exc):
    """Короткая категория отказа для итогового отчёта."""
    if isinstance(exc, (TrackUnavailableError, TrackDeniedError)):
        return str(getattr(exc, "reason", exc))
    if isinstance(exc, AuthExpiredError):
        return "истёк вход: %s" % exc
    if is_network_error(exc):
        return "сеть: %s" % exc
    if is_throttle_error(exc):
        return "отказ Яндекса: %s" % exc
    if is_auth_error(exc):
        return "нет прав на трек: %s" % exc
    return "прочее: %s" % exc


# Качество звука от лучшего к худшему: ключ настройки, название и запрос
# нового способа (качество и допустимые кодеки). Если выбранного варианта у
# трека нет, программа берёт следующий вниз по этому списку.
QUALITIES = (
    ("flac", "FLAC без потерь", "lossless", ["flac", "flac-mp4"]),
    ("aac256", "AAC 256", "hq", ["aac-mp4", "aac"]),
    ("mp3_320", "MP3 320", "hq", ["mp3"]),
    ("aac192", "AAC 192", "nq", ["aac-mp4", "aac"]),
    ("mp3_192", "MP3 192", "nq", ["mp3"]),
    ("heaac64", "HE-AAC 64", "lq", ["he-aac-mp4", "he-aac"]),
)
QUALITY_KEYS = [item[0] for item in QUALITIES]
DEFAULT_QUALITY = QUALITY_KEYS[0]
# Сколько вариантов держать про запас при скачивании, если первый не скачался.
DOWNLOAD_FALLBACKS = 3


def quality_title(key):
    for item in QUALITIES:
        if item[0] == key:
            return item[1]
    return str(key)


def classify_variant(codec, bitrate):
    """К какому пункту списка качества относится ответ Яндекса."""
    codec = (codec or "").lower()
    bitrate = bitrate or 0
    if codec.startswith("flac"):
        return "flac"
    if codec.startswith("he-aac"):
        return "heaac64"
    if codec.startswith("aac"):
        return "aac256" if bitrate >= 224 else "aac192"
    if codec == "mp3":
        return "mp3_320" if bitrate >= 256 else "mp3_192"
    return None


class Variant(object):
    """Один доступный вариант трека: откуда он и как получить ссылку."""

    def __init__(self, key, codec, bitrate, source, urls=None, info=None):
        self.key = key
        self.codec = codec
        self.bitrate = bitrate
        self.source = source
        self.urls = list(urls or [])
        self.info = info

    def links(self):
        """Ссылки на файл: у нового способа сразу несколько зеркал."""
        if self.urls:
            return list(self.urls)
        return [self.info.get_direct_link()]

    def __repr__(self):
        return "%s (%s %s, %s)" % (
            quality_title(self.key), self.codec, self.bitrate, self.source
        )


def _track_ref(track):
    return getattr(track, "track_id", None) or str(getattr(track, "id", ""))


# Формат каждого пункта: если выбран MP3 или AAC, программа сперва
# спускается внутри него и только потом берёт другой формат.
FAMILY = {
    "flac": "flac",
    "aac256": "aac",
    "aac192": "aac",
    "heaac64": "aac",
    "mp3_320": "mp3",
    "mp3_192": "mp3",
}
FAMILY_TITLE = {"flac": "FLAC", "aac": "AAC", "mp3": "MP3"}

# Порядок поиска для каждой настройки: сначала всё в том же формате
# (ниже, потом выше), затем ближайшее в другом. FLAC без него идёт по
# общему списку к лучшему сжатому.
QUALITY_ORDER = {
    "flac": ["flac", "aac256", "mp3_320", "aac192", "mp3_192", "heaac64"],
    "aac256": ["aac256", "aac192", "heaac64", "mp3_320", "mp3_192", "flac"],
    "aac192": ["aac192", "heaac64", "aac256", "mp3_192", "mp3_320", "flac"],
    "heaac64": ["heaac64", "aac192", "aac256", "mp3_192", "mp3_320", "flac"],
    "mp3_320": ["mp3_320", "mp3_192", "aac256", "aac192", "heaac64", "flac"],
    "mp3_192": ["mp3_192", "mp3_320", "aac192", "aac256", "heaac64", "flac"],
}


def _quick_chain(key):
    """Пункты, на которые отвечает один общий запрос: выбранный и всё ниже.

    У FLAC это весь список, у остальных только их же формат: Яндекс на
    такой запрос отдаёт лучшее в этом формате не выше запрошенного.
    """
    below = QUALITY_KEYS[QUALITY_KEYS.index(key):]
    if key == "flac":
        return below
    return [item for item in below if FAMILY[item] == FAMILY[key]]


def _codecs_of(keys):
    codecs = []
    for item in QUALITIES:
        if item[0] in keys:
            for codec in item[3]:
                if codec not in codecs:
                    codecs.append(codec)
    return codecs


def switch_note(preferred, key, track=None):
    """Текст для строки состояния, если выбранного формата у трека нет."""
    if track is not None and is_book_chapter(track) and key == "mp3_192":
        return None
    if preferred not in FAMILY or key not in FAMILY:
        return None
    wanted = FAMILY[preferred]
    if wanted == "flac" or FAMILY[key] == wanted:
        return None
    return "%s у трека нет, взят %s" % (FAMILY_TITLE[wanted], quality_title(key))


def file_matches_quality(path, preferred, track=None):
    """Совпадает ли скачанный файл с выбранным форматом."""
    ext = os.path.splitext(path or "")[1].lower()
    if track is not None and is_book_chapter(track) and ext == ".mp3":
        return True
    wanted = FAMILY.get(preferred)
    if wanted not in ("mp3", "aac"):
        return True
    return ext == (".mp3" if wanted == "mp3" else ".m4a")


def _file_info_variant(client, track, key, codecs=None):
    """Новый способ: спросить у Яндекса конкретный вариант.

    Яндекс сам отдаёт лучшее, что есть не выше запрошенного, поэтому ответ
    может оказаться другим пунктом списка: его тоже запоминаем.
    """
    _key, _title, quality, own_codecs = QUALITIES[QUALITY_KEYS.index(key)]
    codecs = codecs or own_codecs
    started = time.time()
    file_info = client.tracks_file_info(
        _track_ref(track), quality=quality, codecs=codecs, transport="raw"
    )
    info = getattr(file_info, "download_info", None) or file_info
    if info is None:
        log.debug("Новый способ: на %s ответа нет", quality_title(key))
        return None
    codec = getattr(info, "codec", None)
    bitrate = getattr(info, "bitrate", None)
    transport = getattr(info, "transport", None)
    urls = list(getattr(info, "urls", None) or [])
    if not urls and getattr(info, "url", None):
        urls = [info.url]
    got = classify_variant(codec, bitrate)
    log.debug(
        "Новый способ за %.2f с: просил %s, пришло %s %s, доставка %s, зеркал %d",
        time.time() - started,
        quality_title(key),
        codec,
        bitrate,
        transport,
        len(urls),
    )
    if got is None or not urls:
        return None
    if transport and transport != "raw":
        log.warning("Новый способ отдал зашифрованный файл (%s), пропускаю", transport)
        return None
    return Variant(got, codec, bitrate, "новый способ", urls=urls)


def _old_variants(track):
    """Старый способ: только MP3, все варианты одним запросом."""
    started = time.time()
    try:
        infos = track.get_download_info(get_direct_links=False)
    except Exception as exc:
        log.error(
            "get_download_info не ответил за %.2f с:\n%s",
            time.time() - started,
            debug.exception_details(exc),
        )
        raise
    log.debug(
        "Старый способ: вариантов %d за %.2f с: %s",
        len(infos or []),
        time.time() - started,
        debug.describe_download_info(infos),
    )
    found = {}
    for info in infos or []:
        key = classify_variant(
            getattr(info, "codec", None), getattr(info, "bitrate_in_kbps", None)
        )
        if key and key not in found:
            found[key] = Variant(
                key,
                getattr(info, "codec", None),
                getattr(info, "bitrate_in_kbps", None),
                "старый способ",
                info=info,
            )
    return found


def is_book_chapter(track):
    """Является ли запись главой аудиокниги."""
    if track is None:
        return False
    if getattr(track, "type", None) == "audiobook":
        return True
    for album in getattr(track, "albums", None) or []:
        if getattr(album, "type", None) == "audiobook" or getattr(album, "meta_type", None) == "audiobook":
            return True
    return False


def quality_variants(client, track, preferred=None):
    """Доступные варианты трека в порядке поиска для выбранного качества.

    Выдаёт по одному, чтобы для воспроизведения хватало одного-двух запросов.
    Если новый способ отказал (например, Яндекс сменил ключ подписи),
    дальше работает старый способ с MP3. Если выбран MP3, а новый способ
    MP3 не дал, старый спрашивается до перехода на другой формат.
    Для глав книг сначала запрашивается MP3 192 вместо HE-AAC 64.
    """
    if preferred not in QUALITY_KEYS:
        preferred = DEFAULT_QUALITY
    order = list(QUALITY_ORDER[preferred])
    found = {}
    asked = set()
    yielded = set()
    new_works = True
    old = None

    def new_failed(exc):
        log.warning(
            "Новый способ не сработал для трека %s, перехожу на MP3:\n%s",
            getattr(track, "id", None),
            debug.exception_details(exc),
        )

    if is_book_chapter(track):
        asked.add("mp3_192")
        try:
            got = _file_info_variant(client, track, "mp3_192")
        except Exception as exc:
            new_works = False
            new_failed(exc)
        else:
            if got is not None:
                found[got.key] = got
        variant = found.get("mp3_192")
        if variant is None:
            if old is None:
                old = _old_variants(track)
            variant = old.get("mp3_192")
            if variant is not None:
                found["mp3_192"] = variant
        if variant is not None:
            yielded.add("mp3_192")
            log.info(
                "Глава книги %s: выбран MP3 192 (%r)",
                getattr(track, "id", None),
                variant,
            )
            yield variant

    # Один запрос вместо перебора: если ответ ниже выбранного, всего,
    # что между ними, у трека нет, и спрашивать об этом незачем.
    chain = _quick_chain(preferred)
    if new_works and preferred not in asked:
        try:
            got = _file_info_variant(client, track, preferred, codecs=_codecs_of(chain))
        except Exception as exc:
            new_works = False
            new_failed(exc)
        else:
            if got is not None:
                found.setdefault(got.key, got)
                if got.key in chain:
                    asked.update(chain[:chain.index(got.key) + 1])

    for key in order:
        if key in yielded:
            continue
        variant = found.get(key)
        if variant is None and new_works and key not in asked:
            asked.add(key)
            try:
                got = _file_info_variant(client, track, key)
            except Exception as exc:
                new_works = False
                new_failed(exc)
            else:
                if got is not None:
                    found.setdefault(got.key, got)
                variant = found.get(key)
        if variant is None and FAMILY[key] == "mp3" and (
            not new_works
            or (
                FAMILY[preferred] == "mp3"
                and not any(FAMILY[item] == "mp3" for item in found)
            )
        ):
            if old is None:
                old = _old_variants(track)
            variant = old.get(key)
        if variant is not None:
            yielded.add(key)
            note = switch_note(preferred, variant.key, track=track)
            log.info(
                "Трек %s: подходит %r (выбрано в настройках: %s)%s",
                getattr(track, "id", None),
                variant,
                quality_title(preferred),
                ", " + note if note else "",
            )
            yield variant
    if not found and old is not None and not old:
        log.error(
            "Пустой список вариантов для трека %s: %s",
            getattr(track, "id", None),
            debug.describe_track(track),
        )


def _lowest_above(client, track):
    """Ниже выбранного ничего нет: беру самый скромный из тех, что выше."""
    found = list(quality_variants(client, track, DEFAULT_QUALITY))
    if found:
        log.info(
            "Трек %s: ниже выбранного качества ничего нет, беру %r",
            getattr(track, "id", None),
            found[-1],
        )
        return found[-1]
    raise NoLinkError("Яндекс не дал ссылку на этот трек")


def first_variant(client, track, preferred=None):
    for variant in quality_variants(client, track, preferred):
        return variant
    return _lowest_above(client, track)


def download_list(client, track, preferred=None):
    """Варианты для скачивания: выбранный и пара запасных ниже по списку."""
    result = []
    for variant in quality_variants(client, track, preferred):
        result.append(variant)
        if len(result) >= DOWNLOAD_FALLBACKS:
            break
    if not result:
        result.append(_lowest_above(client, track))
    return result


def remove_part(temporary_path):
    """Убрать недокачанный файл, чтобы он не мешал следующей попытке."""
    try:
        os.remove(temporary_path)
        log.debug("Недокачанный файл удалён: %s", temporary_path)
    except OSError as remove_error:
        log.debug("Недокачанный файл не удалён: %s", remove_error)


# Докачка: сколько раз подряд можно продолжать без единого нового байта
# и сколько всего продолжений допустимо на один файл.
RESUME_STALLED_LIMIT = 3
RESUME_TOTAL_LIMIT = 40
RESUME_PAUSE = (1, 2, 4, 6)


def _range_start_total(response):
    """Начало куска и полный размер из заголовка Content-Range."""
    value = response.headers.get("content-range") or ""
    match = re.match(r"\s*bytes\s+(\d+)-\d+/(\d+|\*)", value)
    if not match:
        return None, 0
    total = match.group(2)
    return int(match.group(1)), (int(total) if total != "*" else 0)


def fetch_to_file(url, temporary_path, on_progress=None):
    """Скачать ссылку в файл. При обрыве связи продолжает с того же места
    запросом с Range, а не качает заново; если сервер Range не понимает,
    начинает файл с нуля."""
    started = time.time()
    downloaded = 0
    total = 0
    resumes = 0
    stalled = 0
    open(temporary_path, "wb").close()
    while True:
        headers = {"Range": "bytes=%d-" % downloaded} if downloaded else {}
        before = downloaded
        try:
            with requests.get(
                url, stream=True, timeout=(15, 60), headers=headers
            ) as response:
                log.debug(
                    "Ответ сервера: %s %s, с байта %d, заголовки: %r",
                    response.status_code,
                    getattr(response, "reason", ""),
                    downloaded,
                    dict(response.headers),
                )
                if downloaded and response.status_code == 416 and total and downloaded >= total:
                    break  # всё уже скачано, сервер так и говорит
                response.raise_for_status()
                mode = "ab" if downloaded else "wb"
                if downloaded and response.status_code == 206:
                    offset, full = _range_start_total(response)
                    if offset != downloaded:
                        log.warning(
                            "Сервер прислал кусок не с того места (%r вместо %d), качаю заново",
                            offset,
                            downloaded,
                        )
                        downloaded = 0
                        mode = "wb"
                        response.close()
                        continue
                    if full:
                        total = full
                elif downloaded:
                    log.warning(
                        "Сервер не понял докачку (код %s), качаю файл с начала",
                        response.status_code,
                    )
                    downloaded = 0
                    mode = "wb"
                    total = int(response.headers.get("content-length") or 0)
                else:
                    _offset, full = _range_start_total(response)
                    total = full or int(response.headers.get("content-length") or 0)
                with open(temporary_path, mode) as output:
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        output.write(chunk)
                        downloaded += len(chunk)
                        if on_progress and on_progress(downloaded, total) is False:
                            log.warning(
                                "Скачивание отменено на %d из %d байт", downloaded, total
                            )
                            raise DownloadCancelled("Скачивание отменено")
            if total and downloaded < total:
                raise requests.exceptions.ChunkedEncodingError(
                    "Сервер закрыл соединение на %d из %d байт" % (downloaded, total)
                )
            break
        except DownloadCancelled:
            raise
        except Exception as exc:
            if not is_network_error(exc):
                raise
            resumes += 1
            stalled = stalled + 1 if downloaded <= before else 0
            if stalled > RESUME_STALLED_LIMIT or resumes > RESUME_TOTAL_LIMIT:
                log.error(
                    "Докачка не помогла: %d продолжений, %d подряд без данных, "
                    "получено %d из %d байт",
                    resumes,
                    stalled,
                    downloaded,
                    total,
                )
                raise
            pause = RESUME_PAUSE[min(stalled, len(RESUME_PAUSE) - 1)]
            log.warning(
                "Обрыв на %d из %d байт (%s), продолжаю с этого места через %d с, "
                "продолжение %d",
                downloaded,
                total,
                type(exc).__name__,
                pause,
                resumes,
            )
            time.sleep(pause)
    spent = max(time.time() - started, 0.001)
    log.info(
        "Данные получены: %d байт из объявленных %d за %.2f с, %.0f КБ/с, продолжений %d",
        downloaded,
        total,
        spent,
        (downloaded / 1024.0) / spent,
        resumes,
    )
    if total and downloaded != total:
        log.error("Размер не совпал: скачано %d, ожидалось %d", downloaded, total)
        raise RuntimeError(
            "Файл пришёл не полностью: %d из %d байт" % (downloaded, total)
        )
    return downloaded, total


def _cover_bytes(track, client=None):
    """Обложка трека или альбома в максимальном размере."""
    uri = getattr(track, "cover_uri", None)
    if not uri:
        albums = getattr(track, "albums", None) or []
        if albums:
            uri = getattr(albums[0], "cover_uri", None)
    if not uri:
        return None
    url = "https://" + uri.replace("%%", "1000x1000")
    response = requests.get(url, timeout=(15, 60))
    response.raise_for_status()
    return response.content


def collect_meta(track, client=None):
    """Собрать всё, что Яндекс знает о треке."""
    albums = getattr(track, "albums", None) or []
    album = albums[0] if albums else None
    meta = {
        "title": track.title or "",
        "version": getattr(track, "version", None) or "",
        "artists": list(track.artists_name()) if getattr(track, "artists", None) else [],
        "album": "",
        "album_type": "Альбом",
        "album_artists": [],
        "year": "",
        "genre": "",
        "labels": [],
        "track_number": None,
        "track_total": None,
        "disc_number": None,
        "disc_total": None,
        "lyricist": getattr(track, "lyrics_info", None),
        "track_id": str(getattr(track, "id", "") or ""),
        "album_id": "",
        "explicit": (getattr(track, "content_warning", None) or "") == "explicit",
        "duration_ms": getattr(track, "duration_ms", None),
    }
    if album is not None:
        meta["album"] = full_title(album, "")
        meta["album_type"] = album_type_title(album)
        meta["album_id"] = str(getattr(album, "id", "") or "")
        meta["album_artists"] = [
            a.name for a in (getattr(album, "artists", None) or []) if a.name
        ]
        meta["year"] = str(getattr(album, "year", "") or "")
        release = getattr(album, "release_date", None)
        if release:
            meta["year"] = str(release)[:10]
        genre = getattr(album, "genre", None)
        if genre:
            meta["genre"] = genre
        meta["labels"] = [
            getattr(l, "name", None) or str(l)
            for l in (getattr(album, "labels", None) or [])
        ]
        meta["track_total"] = getattr(album, "track_count", None)
        position = getattr(album, "track_position", None)
        if position is not None:
            meta["track_number"] = getattr(position, "index", None)
            meta["disc_number"] = getattr(position, "volume", None)
        meta["disc_total"] = len(getattr(album, "volumes", None) or []) or None
    if getattr(track, "_custom_track_number", None) is not None:
        meta["track_number"] = track._custom_track_number
    if getattr(track, "_custom_track_total", None) is not None:
        meta["track_total"] = track._custom_track_total
    return meta


def write_tags(path, track, client=None, cover=True):
    """Записать в файл все доступные теги и обложку."""
    from mutagen.id3 import (
        ID3,
        APIC,
        COMM,
        TALB,
        TCON,
        TDRC,
        TIT2,
        TIT3,
        TLEN,
        TPE1,
        TPE2,
        TPOS,
        TPUB,
        TRCK,
        TXXX,
    )

    meta = collect_meta(track, client)
    tags = ID3()

    def put(frame):
        tags.add(frame)

    put(TIT2(encoding=3, text=with_version(meta["title"], meta["version"])))
    if meta["version"]:
        put(TIT3(encoding=3, text=meta["version"]))
    if meta["artists"]:
        put(TPE1(encoding=3, text=", ".join(meta["artists"])))
    if meta["album_artists"]:
        put(TPE2(encoding=3, text=", ".join(meta["album_artists"])))
    if meta["album"]:
        put(TALB(encoding=3, text=meta["album"]))
    if meta["year"]:
        put(TDRC(encoding=3, text=meta["year"]))
    if meta["genre"]:
        put(TCON(encoding=3, text=meta["genre"]))
    if meta["labels"]:
        put(TPUB(encoding=3, text=", ".join(meta["labels"])))
    if meta["track_number"]:
        text = str(meta["track_number"])
        if meta["track_total"]:
            text += "/" + str(meta["track_total"])
        put(TRCK(encoding=3, text=text))
    if meta["disc_number"]:
        text = str(meta["disc_number"])
        if meta["disc_total"]:
            text += "/" + str(meta["disc_total"])
        put(TPOS(encoding=3, text=text))
    if meta["duration_ms"]:
        put(TLEN(encoding=3, text=str(int(meta["duration_ms"]))))
    if meta["explicit"]:
        put(COMM(encoding=3, lang="rus", desc="", text="Explicit"))
    if meta["track_id"]:
        put(TXXX(encoding=3, desc="YANDEX_TRACK_ID", text=meta["track_id"]))
    if meta["album_id"]:
        put(TXXX(encoding=3, desc="YANDEX_ALBUM_ID", text=meta["album_id"]))

    if cover:
        try:
            data = _cover_bytes(track, client)
        except Exception as exc:
            log.warning("Обложка не скачалась:\n%s", debug.exception_details(exc))
            data = None
        if data:
            put(
                APIC(
                    encoding=3,
                    mime="image/jpeg",
                    type=3,
                    desc="Cover",
                    data=data,
                )
            )

    tags.save(path, v2_version=3)
    return meta


def index_tracks(raw):
    """Треки ответа Яндекса по их номерам, с альбомом и без."""
    found = {}
    for track in raw or []:
        if not track:
            continue
        for key in (getattr(track, "id", None), getattr(track, "track_id", None)):
            if key:
                found.setdefault(str(key), track)
                found.setdefault(str(key).split(":")[0], track)
    return found


def match_tracks(ids, raw):
    """Разложить ответ по запрошенному порядку; пропавшие треки выпадают,
    не сдвигая остальные."""
    found = index_tracks(raw)
    result = []
    for track_id in ids:
        key = str(track_id)
        track = found.get(key) or found.get(key.split(":")[0])
        if track is not None:
            result.append(track)
    return result


AUDIO_EXTENSIONS = (".mp3", ".m4a", ".aac")


def detect_audio(path):
    """Что на самом деле лежит в файле: mp3, AAC в контейнере MP4 или
    голый поток AAC. Решаю по первым байтам, а не по ответу Яндекса."""
    with open(path, "rb") as f:
        head = f.read(12)
    if head[:4] == b"fLaC":
        return "flac"
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return "m4a"
    if head[:3] == b"ID3":
        return "mp3"
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xF6) == 0xF0:
        return "aac"
    return "mp3"


def write_mp4_tags(path, track, client=None, cover=True):
    """Теги и обложка для m4a."""
    from mutagen.mp4 import MP4, MP4Cover

    meta = collect_meta(track, client)
    audio = MP4(path)
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    tags["\xa9nam"] = [with_version(meta["title"], meta["version"])]
    if meta["artists"]:
        tags["\xa9ART"] = [", ".join(meta["artists"])]
    if meta["album_artists"]:
        tags["aART"] = [", ".join(meta["album_artists"])]
    if meta["album"]:
        tags["\xa9alb"] = [meta["album"]]
    if meta["year"]:
        tags["\xa9day"] = [str(meta["year"])]
    if meta["genre"]:
        tags["\xa9gen"] = [meta["genre"]]
    if meta["track_number"]:
        tags["trkn"] = [(int(meta["track_number"]), int(meta["track_total"] or 0))]
    if meta["disc_number"]:
        tags["disk"] = [(int(meta["disc_number"]), int(meta["disc_total"] or 0))]
    if cover:
        try:
            data = _cover_bytes(track, client)
        except Exception as exc:
            log.warning("Обложка не скачалась:\n%s", debug.exception_details(exc))
            data = None
        if data:
            tags["covr"] = [MP4Cover(data, imageformat=MP4Cover.FORMAT_JPEG)]
    audio.save()
    return meta


def write_flac_tags(path, track, client=None, cover=True):
    """Теги и обложка для .flac."""
    from mutagen.flac import FLAC, Picture

    meta = collect_meta(track, client)
    audio = FLAC(path)
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    tags["title"] = with_version(meta["title"], meta["version"])
    if meta["artists"]:
        tags["artist"] = ", ".join(meta["artists"])
    if meta["album_artists"]:
        tags["albumartist"] = ", ".join(meta["album_artists"])
    if meta["album"]:
        tags["album"] = meta["album"]
    if meta["year"]:
        tags["date"] = str(meta["year"])
    if meta["genre"]:
        tags["genre"] = meta["genre"]
    if meta["track_number"]:
        tags["tracknumber"] = str(int(meta["track_number"]))
        if meta["track_total"]:
            tags["tracktotal"] = str(int(meta["track_total"]))
    if meta["disc_number"]:
        tags["discnumber"] = str(int(meta["disc_number"]))
        if meta["disc_total"]:
            tags["disctotal"] = str(int(meta["disc_total"]))
    if cover:
        try:
            data = _cover_bytes(track, client)
        except Exception as exc:
            log.warning("Обложка не скачалась:\n%s", debug.exception_details(exc))
            data = None
        if data:
            picture = Picture()
            picture.type = 3
            picture.mime = "image/jpeg"
            picture.data = data
            audio.clear_pictures()
            audio.add_picture(picture)
    audio.save()
    return meta


def safe_filename(name):
    name = BAD_CHARS.sub("_", name).strip().strip(".")
    return name[:150] or "track"


def with_version(title, version):
    """Название с версией в скобках: «Трек (Remix 2026)»."""
    title = title or ""
    version = (version or "").strip()
    if version and "(%s)" % version.lower() not in title.lower():
        return "%s (%s)" % (title, version) if title else version
    return title


def full_title(obj, default="Без названия"):
    """Название трека или альбома вместе с его версией из Яндекса."""
    return with_version(getattr(obj, "title", None) or "", getattr(obj, "version", None)) or default


def track_title(track):
    artists = ", ".join(track.artists_name()) if track.artists else "Неизвестен"
    return artists, full_title(track)


def format_duration(ms):
    total = int((ms or 0) / 1000)
    return "%d:%02d" % (total // 60, total % 60)


def display_line(track):
    artists, title = track_title(track)
    return "%s - %s  %s" % (artists, title, format_duration(track.duration_ms))



# ── поиск по видам ──
SEARCH_KINDS = (
    ("all", "Всё"),
    ("track", "Треки"),
    ("artist", "Исполнители"),
    ("album", "Альбомы"),
    ("playlist", "Плейлисты"),
    ("podcast", "Подкасты"),
    ("book", "Аудиокниги"),
)
SEARCH_KIND_KEYS = [key for key, _title in SEARCH_KINDS]
ENTRY_TITLES = {
    "track": "Трек",
    "episode": "Выпуск",
    "chapter": "Глава",
    "artist": "Исполнитель",
    "album": "Альбом",
    "playlist": "Плейлист",
    "podcast": "Подкаст",
    "book": "Книга",
    "artist_tracks": "Все треки",
    "chart": "Чарт",
}
# Книги в поиске ищутся вместе с подкастами: отбор на нашей стороне,
# поэтому страниц без единой книги может быть несколько подряд.
SEARCH_EMPTY_PAGES = 5
# Страница исполнителя: сколько брать за запрос и сколько страниц максимум.
ARTIST_PAGE_SIZE = 100
ARTIST_PAGE_LIMIT = 20


def plural(count, one, few, many):
    """Слово в нужном числе: 1 трек, 2 трека, 5 треков."""
    count = abs(int(count or 0))
    if count % 10 == 1 and count % 100 != 11:
        return one
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return few
    return many


def counted(count, one, few, many):
    return "%d %s" % (count or 0, plural(count, one, few, many))


def album_kind(album):
    """Альбом, подкаст или книга: для API всё это альбомы с пометкой."""
    if getattr(album, "type", None) == "audiobook" or getattr(album, "meta_type", None) == "audiobook":
        return "book"
    if getattr(album, "meta_type", None) == "podcast" or getattr(album, "type", None) == "podcast":
        return "podcast"
    return "album"


ALBUM_TYPE_TITLES = {
    None: "Альбом",
    "": "Альбом",
    "album": "Альбом",
    "music": "Альбом",
    "single": "Сингл",
    "compilation": "Сборник",
    "ep": "Мини-альбом",
    "podcast": "Подкаст",
    "audiobook": "Книга",
}


def album_type_title(album):
    """Название типа релиза: Альбом, Сингл, Сборник, Подкаст или Книга."""
    if album is None:
        return "Альбом"
    kind = album_kind(album)
    if kind == "book":
        return "Книга"
    if kind == "podcast":
        return "Подкаст"
    raw_type = getattr(album, "type", None)
    if raw_type in ALBUM_TYPE_TITLES:
        return ALBUM_TYPE_TITLES[raw_type]
    log.info(
        "Неизвестный тип релиза у альбома %s: %r",
        getattr(album, "id", None),
        raw_type,
    )
    return "Альбом"


def track_kind(track):
    """Обычный трек, выпуск подкаста или глава книги."""
    kind = getattr(track, "type", None)
    if kind == "podcast-episode":
        return "episode"
    if kind == "audiobook" or is_book_chapter(track):
        return "chapter"
    return "track"


def playlist_like_id(playlist):
    """Идентификатор плейлиста вида owner_uid:kind для лайков."""
    if playlist is None:
        return None
    owner = getattr(playlist, "owner", None)
    uid = getattr(owner, "uid", None) or getattr(playlist, "uid", None)
    kind = getattr(playlist, "kind", None)
    if uid is not None and kind is not None:
        return "%s:%s" % (uid, kind)
    return None


class SearchItem(object):
    """Найденный не трек: исполнитель, альбом, плейлист, подкаст или книга."""

    def __init__(self, kind, obj, label=None, line=None):
        self.kind = kind
        self.obj = obj
        # Своя пометка перед строкой: «Сингл», «Сборник» и т. п.
        if label is None and kind == "album" and obj is not None:
            label = album_type_title(obj)
        self.label = label
        self.line = line or self._describe()
        self.key = "%s:%s" % (kind, self._ident())

    def _ident(self):
        obj = self.obj
        if isinstance(obj, (str, int)):
            return str(obj)
        if self.kind == "playlist":
            owner = getattr(getattr(obj, "owner", None), "uid", None) or getattr(obj, "uid", None)
            kind = getattr(obj, "kind", None)
            if owner is not None and kind is not None:
                return "%s:%s" % (owner, kind)
            return getattr(obj, "playlist_uuid", None) or id(obj)
        return getattr(obj, "id", None) or id(obj)

    def _describe(self):
        obj = self.obj
        raw_title = getattr(obj, "title", None) or getattr(obj, "name", None) or "Без названия"
        title = with_version(raw_title, getattr(obj, "version", None)) or "Без названия"
        count = getattr(obj, "track_count", None)
        if self.kind == "artist":
            return title
        if self.kind == "album":
            artists = ", ".join(
                a.name for a in (getattr(obj, "artists", None) or []) if getattr(a, "name", None)
            )
            line = "%s - %s" % (artists, title) if artists else title
            year = getattr(obj, "year", None)
            if year:
                line += " (%s)" % year
            if count:
                line += ", " + counted(count, "трек", "трека", "треков")
            return line
        if self.kind == "playlist":
            line = title
            if count is not None:
                line += ", " + counted(count, "трек", "трека", "треков")
            owner = getattr(obj, "owner", None)
            name = getattr(owner, "name", None) or getattr(owner, "login", None)
            if name and not str(name).startswith("yamusic-"):
                line += ", автор " + name
            return line
        if self.kind == "podcast":
            if count:
                return "%s, %s" % (title, counted(count, "выпуск", "выпуска", "выпусков"))
            return title
        if self.kind == "book":
            if count:
                return "%s, %s" % (title, counted(count, "часть", "части", "частей"))
            return title
        return title

    def title(self):
        """Пометка вида перед строкой."""
        if self.label:
            return self.label
        if self.kind == "album" and self.obj is not None:
            return album_type_title(self.obj)
        return ENTRY_TITLES.get(self.kind, "")

    def __repr__(self):
        return "%s: %s" % (self.title(), self.line)


MUSIC_URL_RE = re.compile(
    r"(?:https?://)?(?:(?:www|m)\.)?music\.yandex\.[a-z0-9.-]+/([^\s]+)",
    re.IGNORECASE,
)

LRC_TIME_RE = re.compile(r"\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]\s*")


def strip_lrc_timestamps(text):
    """Убрать таймкоды из текста песни в формате LRC."""
    lines = []
    for raw in (text or "").splitlines():
        cleaned = LRC_TIME_RE.sub("", raw).strip()
        if re.match(r"^\[(ti|ar|al|by|offset|length):.*\]$", cleaned, re.IGNORECASE):
            continue
        lines.append(cleaned)
    return "\n".join(lines).strip()


def parse_music_url(text):
    """Разобрать ссылку music.yandex.* любого домена в (вид, идентификатор)."""
    match = MUSIC_URL_RE.search(text or "")
    if not match:
        return None
    tail = match.group(1).rstrip(".,;!)\"'")
    if "#" in tail:
        before_hash, after_hash = tail.split("#", 1)
        if re.match(r"^/?(?:track|album|artist|playlist|users)/", after_hash, re.IGNORECASE):
            tail = after_hash
        else:
            tail = before_hash
    if "?" in tail:
        path_part, query_part = tail.split("?", 1)
    else:
        path_part, query_part = tail, ""
    parts = [p for p in path_part.strip("/").split("/") if p]
    if not parts:
        return None
    track_param = None
    if query_part:
        m_track = re.search(r"(?:^|&)trackId=(\d+)", query_part)
        if m_track:
            track_param = m_track.group(1)
    if parts[0].lower() == "iframe" and len(parts) >= 3:
        sub = parts[1].lower()
        if sub in ("playlist", "playlists") and len(parts) >= 4:
            return ("user_playlist", (parts[2], parts[3]))
        if sub == "track":
            if len(parts) >= 4:
                return ("track", "%s:%s" % (parts[2], parts[3]))
            return ("track", parts[2])
        if sub == "album":
            return ("album", parts[2])
    for i, part in enumerate(parts):
        low = part.lower()
        if low in ("album", "podcasts", "audiobooks") and i + 1 < len(parts):
            album_id = parts[i + 1]
            if i + 3 < len(parts) and parts[i + 2].lower() == "track":
                track_id = parts[i + 3]
                return ("track", "%s:%s" % (track_id, album_id))
            if track_param:
                return ("track", "%s:%s" % (track_param, album_id))
            return ("album", album_id)
        if low == "track" and i + 1 < len(parts):
            if i + 2 < len(parts) and parts[i + 2].isdigit():
                return ("track", "%s:%s" % (parts[i + 1], parts[i + 2]))
            return ("track", parts[i + 1])
        if low == "artist" and i + 1 < len(parts):
            return ("artist", parts[i + 1])
        if low == "users" and i + 3 < len(parts) and parts[i + 2].lower() in ("playlists", "playlist"):
            return ("user_playlist", (parts[i + 1], parts[i + 3]))
        if low in ("playlists", "playlist") and i + 1 < len(parts):
            return ("playlist_uuid", parts[i + 1])
    return None


def entry_key(entry):
    """Ключ для отбрасывания повторов в выдаче поиска."""
    if isinstance(entry, SearchItem):
        return entry.key
    return "track:%s" % (getattr(entry, "id", None) or id(entry))


def _search_entry(kind, obj):
    """Объект из ответа поиска — в трек или в найденный элемент."""
    if obj is None:
        return None
    if kind in ("track", "podcast_episode"):
        return obj
    if kind in ("album", "podcast"):
        return SearchItem(album_kind(obj), obj)
    if kind in ("artist", "playlist"):
        return SearchItem(kind, obj)
    return None


def _block_more(block, page):
    """Есть ли у блока выдачи следующая страница."""
    if block is None or not block.results:
        return False
    per_page = int(getattr(block, "per_page", 0) or len(block.results))
    return (page + 1) * per_page < int(getattr(block, "total", 0) or 0)


class YM:
    def __init__(self, token):
        started = time.time()
        self.token = token
        self._refresh_lock = threading.Lock()
        self._refresh_done_at = 0.0
        log.info("Создаю клиент Яндекс Музыки, длина токена %d", len(token or ""))
        try:
            self.client = init_client(token)
        except Exception as exc:
            log.error("Клиент не создан:\n%s", debug.exception_details(exc))
            raise
        log.info("Клиент готов за %.2f с", time.time() - started)
        try:
            status = self.client.account_status()
            log.info(
                "Подписка: plus=%r, регион=%r, премиум=%r",
                getattr(getattr(status, "plus", None), "has_plus", None),
                getattr(getattr(status, "account", None), "region", None),
                getattr(status, "subscription", None),
            )
        except Exception as exc:
            log.warning("Состояние аккаунта не прочитано:\n%s", debug.exception_details(exc))

    @property
    def account_name(self):
        try:
            return self.client.me.account.display_name or ""
        except Exception:
            return ""

    # ── поддержание входа ──
    def refresh_auth(self):
        """Молча обновить токен по сохранённому refresh_token."""
        with self._refresh_lock:
            since = time.time() - self._refresh_done_at
            if self._refresh_done_at and since < 60:
                log.info(
                    "Токен уже обновлён %.0f с назад, повторно не обновляю", since
                )
                return True
            saved = config.read_refresh()
            refresh_token = saved.get("refresh_token")
            log.info(
                "Обновление входа: refresh_token %s, выдан %s, срок %s с",
                "есть" if refresh_token else "отсутствует",
                saved.get("issued_at"),
                saved.get("expires_in"),
            )
            if not refresh_token:
                log.error(
                    "Обновить вход нечем: файл %s не содержит refresh_token",
                    config.REFRESH_PATH,
                )
                return False
            try:
                fresh = refresh_access_token(refresh_token)
            except Exception as exc:
                log.error("Обновление токена не удалось:\n%s", debug.exception_details(exc))
                return False
            token = (fresh or {}).get("access_token")
            if not token:
                log.error("OAuth ответил без access_token: %r", fresh)
                return False
            try:
                client = init_client(token)
            except Exception as exc:
                log.error(
                    "Новый токен получен, но клиент не создался:\n%s",
                    debug.exception_details(exc),
                )
                return False
            self.client = client
            self.token = token
            self._refresh_done_at = time.time()
            try:
                config.write_token(token)
                config.write_refresh(
                    fresh.get("refresh_token") or refresh_token, fresh.get("expires_in")
                )
                log.info("Новый токен сохранён рядом с программой")
            except Exception as exc:
                log.error("Новый токен не сохранён:\n%s", debug.exception_details(exc))
            log.info("Вход обновлён без участия пользователя")
            return True

    def refresh_if_needed(self, margin=3600):
        """Заранее обновить токен, если до его конца осталось меньше запаса."""
        saved = config.read_refresh()
        if not saved.get("refresh_token"):
            log.info("Заранее вход не обновить: refresh_token не сохранён")
            return False
        expires_in = saved.get("expires_in")
        issued_at = saved.get("issued_at")
        if not expires_in or not issued_at:
            log.info("Срок жизни токена неизвестен, обновляю на всякий случай")
            return self.refresh_auth()
        left = float(issued_at) + float(expires_in) - time.time()
        log.info("До конца срока токена %.0f с, запас %.0f с", left, float(margin))
        if left > float(margin):
            return True
        log.warning("Срок токена подходит к концу, обновляю заранее")
        return self.refresh_auth()

    def auth_alive(self):
        """Дешёвая проверка: вход ещё живой или уже протух.

        Нужна потому, что библиотека отдаёт UnauthorizedError и на 401, и на
        403: отказ по конкретному треку выглядит точно как истёкший вход.
        """
        started = time.time()
        for pause in (0,) + CAPTCHA_PAUSES[:2]:
            time.sleep(pause)
            try:
                self.client.account_status()
            except CaptchaError:
                continue
            except Exception as exc:
                log.warning(
                    "Проверка входа не прошла за %.2f с, считаю вход протухшим:\n%s",
                    time.time() - started,
                    debug.exception_details(exc),
                )
                return False
            log.info("Проверка входа: аккаунт отвечает, вход живой (%.2f с)", time.time() - started)
            return True
        log.warning("Проверка входа: капча, вход считаю живым")
        return True

    def _call(self, what, action, attempts=4, auth=True):
        """Запрос к Яндексу, переживающий протухший вход и ограничение скорости.

        auth=False для ссылок на файлы: там 403 означает просроченную ссылку,
        а не проблему со входом, и обновлять токен бессмысленно.
        """
        delay = 5
        last = None
        refreshed = False
        captchas = 0
        attempt = 0
        while attempt < attempts:
            attempt += 1
            try:
                return action()
            except DownloadCancelled:
                raise
            except Exception as exc:
                last = exc
                if isinstance(exc, CaptchaError):
                    if captchas >= len(CAPTCHA_PAUSES):
                        log.error("«%s»: капча не отпускает, сдаюсь", what)
                        raise YandexBusyError(
                            "Яндекс временно ограничил запросы, попробуй через минуту"
                        ) from exc
                    pause = CAPTCHA_PAUSES[captchas]
                    captchas += 1
                    log.warning(
                        "«%s»: капча, повтор %d из %d через %d с",
                        what, captchas, len(CAPTCHA_PAUSES), pause,
                    )
                    time.sleep(pause)
                    attempt -= 1
                    continue
                if auth and is_auth_error(exc):
                    log.warning(
                        "«%s»: отказ 401 или 403, попытка %d из %d, проверяю сам вход:"
                        "\n%s",
                        what,
                        attempt,
                        attempts,
                        debug.exception_details(exc),
                    )
                    if self.auth_alive():
                        # Аккаунт отвечает, значит вход ни при чём: отказ
                        # относится к самому треку, ждать и повторять незачем.
                        log.error(
                            "«%s»: вход живой, отказ относится к треку — пропускаю "
                            "без повторов",
                            what,
                        )
                        raise TrackDeniedError(
                            "нет прав на трек: Яндекс отказал (%s)" % exc
                        ) from exc
                    if not refreshed:
                        refreshed = True
                        log.warning("«%s»: вход протух, обновляю токен", what)
                        if self.refresh_auth():
                            continue
                        log.error(
                            "«%s»: токен обновить не удалось, нужен повторный вход",
                            what,
                        )
                        raise AuthExpiredError(
                            "Срок действия входа истёк: %s" % exc
                        ) from exc
                    log.warning(
                        "«%s»: вход не отвечает и после обновления токена — "
                        "считаю это ограничением скорости, попытка %d из %d, пауза %d с",
                        what,
                        attempt,
                        attempts,
                        delay,
                    )
                elif is_throttle_error(exc):
                    log.warning(
                        "«%s»: Яндекс просит подождать, попытка %d из %d, пауза %d с:\n%s",
                        what,
                        attempt,
                        attempts,
                        delay,
                        debug.exception_details(exc),
                    )
                elif is_network_error(exc):
                    log.warning(
                        "«%s»: обрыв связи, попытка %d из %d, пауза %d с:\n%s",
                        what,
                        attempt,
                        attempts,
                        delay,
                        debug.exception_details(exc),
                    )
                else:
                    raise
                if attempt >= attempts:
                    break
                time.sleep(delay)
                delay = min(delay * 3, 120)
        log.error(
            "«%s»: не получилось за %d попыток:\n%s",
            what,
            attempts,
            debug.exception_details(last),
        )
        raise last

    def liked_tracks(self, on_batch=None):
        """Все треки из Мне нравится, порциями по 100.

        Если передан on_batch, после каждой порции возвращаются только новые
        треки и счётчики (показатель, загружено, всего). Это позволяет окну
        показать первые результаты, не дожидаясь всей библиотеки.
        """
        started = time.time()
        log.info("Запрашиваю список «Мне нравится»")
        try:
            short = self._call(
                "список лайков", lambda: self.client.users_likes_tracks()
            )
        except Exception as exc:
            log.error("Список лайков не получен:\n%s", debug.exception_details(exc))
            raise
        if not short:
            log.warning("Яндекс вернул пустой список лайков")
            return []
        ids = [t.track_id for t in short.tracks]
        log.info("Лайков в аккаунте: %d, получены за %.2f с", len(ids), time.time() - started)
        result = []
        for i in range(0, len(ids), 100):
            chunk = ids[i:i + 100]
            chunk_started = time.time()
            try:
                raw = self._call(
                    "порция треков", lambda: self.client.tracks(chunk)
                )
            except Exception as exc:
                log.error(
                    "Порция %d (id %r) не загрузилась:\n%s",
                    i // 100 + 1,
                    chunk,
                    debug.exception_details(exc),
                )
                raise
            batch = match_tracks(chunk, raw)
            if len(batch) != len(chunk):
                log.warning(
                    "Порция %d: запрошено %d, вернулось %d, пустых %d, запрошенные id: %r",
                    i // 100 + 1,
                    len(chunk),
                    len(batch),
                    len(chunk) - len(batch),
                    chunk,
                )
            result.extend(batch)
            log.debug(
                "Порция %d: +%d, итого %d из %d, за %.2f с",
                i // 100 + 1,
                len(batch),
                len(result),
                len(ids),
                time.time() - chunk_started,
            )
            if on_batch and on_batch(batch, len(result), len(ids)) is False:
                log.warning(
                    "Загрузка лайков прервана обработчиком на %d из %d", len(result), len(ids)
                )
                break
        log.info(
            "«Мне нравится» загружено: %d треков из %d за %.2f с",
            len(result),
            len(ids),
            time.time() - started,
        )
        return result

    def user_id(self):
        """Уникальный номер пользователя текущего аккаунта."""
        uid = getattr(self.client, "account_uid", None)
        if uid:
            return uid
        try:
            return self.client.me.account.uid
        except Exception:
            return None

    def like_id(self, track):
        """Идентификатор трека для операций с Мне нравится."""
        return getattr(track, "track_id", None) or getattr(track, "id", None)

    def like(self, track):
        """Добавить трек в Мне нравится."""
        log.info("Ставлю лайк треку %s", self.like_id(track))
        self._call("лайк", lambda: self.client.users_likes_tracks_add(self.like_id(track)))
        return True

    def unlike(self, track):
        """Убрать трек из Мне нравится."""
        log.info("Снимаю лайк с трека %s", self.like_id(track))
        self._call("снятие лайка", lambda: self.client.users_likes_tracks_remove(self.like_id(track)))
        return True

    def dislike_track(self, track):
        """Поставить дизлайк треку."""
        log.info("Ставлю дизлайк треку %s", self.like_id(track))
        self._call("дизлайк трека", lambda: self.client.users_dislikes_tracks_add(self.like_id(track)))
        return True

    def undislike_track(self, track):
        """Снять дизлайк с трека."""
        log.info("Снимаю дизлайк с трека %s", self.like_id(track))
        self._call("снятие дизлайка трека", lambda: self.client.users_dislikes_tracks_remove(self.like_id(track)))
        return True

    def like_entity(self, kind, obj):
        """Добавить альбом, исполнителя, плейлист, подкаст или книгу в Мне нравится."""
        if kind in ("album", "podcast", "book"):
            aid = getattr(obj, "id", None)
            log.info("Ставлю лайк альбому (%s) %s", kind, aid)
            self._call("лайк альбома", lambda: self.client.users_likes_albums_add(aid))
            return True
        if kind in ("artist", "artist_tracks"):
            aid = getattr(obj, "id", None)
            log.info("Ставлю лайк исполнителю %s", aid)
            self._call("лайк исполнителя", lambda: self.client.users_likes_artists_add(aid))
            return True
        if kind == "playlist":
            pid = playlist_like_id(obj)
            if not pid:
                raise RuntimeError("Не удалось определить владельца и номер плейлиста")
            log.info("Ставлю лайк плейлисту %s", pid)
            self._call("лайк плейлиста", lambda: self.client.users_likes_playlists_add(pid))
            return True
        return False

    def unlike_entity(self, kind, obj):
        """Убрать альбом, исполнителя, плейлист, подкаст или книгу из Мне нравится."""
        if kind in ("album", "podcast", "book"):
            aid = getattr(obj, "id", None)
            log.info("Снимаю лайк с альбома (%s) %s", kind, aid)
            self._call("снятие лайка альбома", lambda: self.client.users_likes_albums_remove(aid))
            return True
        if kind in ("artist", "artist_tracks"):
            aid = getattr(obj, "id", None)
            log.info("Снимаю лайк с исполнителя %s", aid)
            self._call("снятие лайка исполнителя", lambda: self.client.users_likes_artists_remove(aid))
            return True
        if kind == "playlist":
            pid = playlist_like_id(obj)
            if not pid:
                raise RuntimeError("Не удалось определить владельца и номер плейлиста")
            log.info("Снимаю лайк с плейлиста %s", pid)
            self._call("снятие лайка плейлиста", lambda: self.client.users_likes_playlists_remove(pid))
            return True
        return False

    def dislike_artist(self, artist):
        """Поставить дизлайк исполнителю."""
        aid = getattr(artist, "id", None)
        log.info("Ставлю дизлайк исполнителю %s", aid)
        self._call("дизлайк исполнителя", lambda: self.client.users_dislikes_artists_add(aid))
        return True

    def undislike_artist(self, artist):
        """Снять дизлайк с исполнителя."""
        aid = getattr(artist, "id", None)
        log.info("Снимаю дизлайк с исполнителя %s", aid)
        self._call("снятие дизлайка исполнителя", lambda: self.client.users_dislikes_artists_remove(aid))
        return True

    def liked_and_disliked_ids(self):
        """Быстро получить номера всех лайкнутых и дизлайкнутых объектов аккаунта."""
        started = time.time()
        state = {
            "tracks": set(),
            "albums": set(),
            "artists": set(),
            "playlists": set(),
            "disliked_tracks": set(),
            "disliked_artists": set(),
        }
        try:
            short = self._call("номера лайкнутых треков", lambda: self.client.users_likes_tracks())
            if short and getattr(short, "tracks", None):
                for t in short.tracks:
                    tid = getattr(t, "id", None) or getattr(t, "track_id", None)
                    if tid is not None:
                        state["tracks"].add(str(tid).split(":")[0])
        except Exception as exc:
            log.warning("Номера лайкнутых треков не получены: %s", exc)
        try:
            albums = self._call("номера лайкнутых альбомов", lambda: self.client.users_likes_albums(rich=False))
            for item in albums or []:
                aid = getattr(item, "id", None) or getattr(getattr(item, "album", None), "id", None)
                if aid is not None:
                    state["albums"].add(str(aid))
        except Exception as exc:
            log.warning("Номера лайкнутых альбомов не получены: %s", exc)
        try:
            artists = self._call("номера лайкнутых исполнителей", lambda: self.client.users_likes_artists(with_timestamps=False))
            for item in artists or []:
                aid = getattr(item, "id", None) or getattr(getattr(item, "artist", None), "id", None)
                if aid is not None:
                    state["artists"].add(str(aid))
        except Exception as exc:
            log.warning("Номера лайкнутых исполнителей не получены: %s", exc)
        try:
            playlists = self._call("номера лайкнутых плейлистов", lambda: self.client.users_likes_playlists())
            for item in playlists or []:
                pl = getattr(item, "playlist", None) or item
                pid = playlist_like_id(pl)
                if pid:
                    state["playlists"].add(pid)
        except Exception as exc:
            log.warning("Номера лайкнутых плейлистов не получены: %s", exc)
        try:
            d_tracks = self._call("номера дизлайкнутых треков", lambda: self.client.users_dislikes_tracks())
            if d_tracks and getattr(d_tracks, "tracks", None):
                for t in d_tracks.tracks:
                    tid = getattr(t, "id", None) or getattr(t, "track_id", None)
                    if tid is not None:
                        state["disliked_tracks"].add(str(tid).split(":")[0])
        except Exception as exc:
            log.warning("Номера дизлайкнутых треков не получены: %s", exc)
        try:
            d_artists = self._call("номера дизлайкнутых исполнителей", lambda: self.client.users_dislikes_artists())
            for item in d_artists or []:
                aid = getattr(item, "id", None) or getattr(getattr(item, "artist", None), "id", None)
                if aid is not None:
                    state["disliked_artists"].add(str(aid))
        except Exception as exc:
            log.warning("Номера дизлайкнутых исполнителей не получены: %s", exc)
        log.info(
            "Сводка лайков за %.2f с: треков %d, альбомов %d, исполнителей %d, "
            "плейлистов %d, дизлайков треков %d, дизлайков исполнителей %d",
            time.time() - started,
            len(state["tracks"]),
            len(state["albums"]),
            len(state["artists"]),
            len(state["playlists"]),
            len(state["disliked_tracks"]),
            len(state["disliked_artists"]),
        )
        return state

    def disliked_tracks(self, on_batch=None):
        """Все дизлайкнутые треки, порциями по 100."""
        started = time.time()
        log.info("Запрашиваю список дизлайкнутых треков")
        short = self._call(
            "список дизлайков треков", lambda: self.client.users_dislikes_tracks()
        )
        if not short or not getattr(short, "tracks", None):
            return []
        ids = [t.track_id for t in short.tracks]
        result = []
        for i in range(0, len(ids), 100):
            chunk = ids[i:i + 100]
            raw = self._call(
                "порция дизлайкнутых треков", lambda chunk=chunk: self.client.tracks(chunk)
            )
            batch = match_tracks(chunk, raw)
            result.extend(batch)
            if on_batch and on_batch(batch, len(result), len(ids)) is False:
                break
        log.info(
            "Дизлайкнутые треки загружены: %d из %d за %.2f с",
            len(result), len(ids), time.time() - started,
        )
        return result

    def liked_albums(self, kind="album"):
        """Лайкнутые альбомы, подкасты или аудиокниги (kind: album, podcast, book)."""
        started = time.time()
        log.info("Запрашиваю лайкнутые альбомы (вид: %s)", kind)
        likes = self._call(
            "лайкнутые альбомы", lambda: self.client.users_likes_albums(rich=True)
        )
        albums = []
        missing_ids = []
        for item in likes or []:
            album = getattr(item, "album", None)
            if album is not None and getattr(album, "title", None):
                albums.append(album)
            else:
                aid = getattr(item, "id", None) or getattr(album, "id", None)
                if aid is not None:
                    missing_ids.append(str(aid))
        if missing_ids:
            for i in range(0, len(missing_ids), 100):
                chunk = missing_ids[i:i + 100]
                fetched = self._call(
                    "догрузка альбомов", lambda chunk=chunk: self.client.albums(chunk)
                )
                albums.extend(a for a in (fetched or []) if a is not None)
        filtered = [a for a in albums if album_kind(a) == kind]
        log.info(
            "Лайкнутые (%s): %d из %d за %.2f с",
            kind, len(filtered), len(albums), time.time() - started,
        )
        return [SearchItem(album_kind(a), a) for a in filtered]

    def liked_artists(self):
        """Лайкнутые исполнители."""
        started = time.time()
        log.info("Запрашиваю лайкнутых исполнителей")
        likes = self._call(
            "лайкнутые исполнители", lambda: self.client.users_likes_artists()
        )
        artists = []
        missing_ids = []
        for item in likes or []:
            artist = getattr(item, "artist", None) or item
            if getattr(artist, "name", None):
                artists.append(artist)
            else:
                aid = getattr(item, "id", None) or getattr(artist, "id", None)
                if aid is not None:
                    missing_ids.append(str(aid))
        if missing_ids:
            for i in range(0, len(missing_ids), 100):
                chunk = missing_ids[i:i + 100]
                fetched = self._call(
                    "догрузка исполнителей", lambda chunk=chunk: self.client.artists(chunk)
                )
                artists.extend(a for a in (fetched or []) if a is not None)
        log.info("Лайкнутых исполнителей: %d за %.2f с", len(artists), time.time() - started)
        return [SearchItem("artist", a) for a in artists]

    def disliked_artists(self):
        """Дизлайкнутые исполнители."""
        started = time.time()
        log.info("Запрашиваю дизлайкнутых исполнителей")
        raw = self._call(
            "дизлайкнутые исполнители", lambda: self.client.users_dislikes_artists()
        )
        artists = []
        missing_ids = []
        for item in raw or []:
            artist = getattr(item, "artist", None) or item
            if getattr(artist, "name", None):
                artists.append(artist)
            else:
                aid = getattr(item, "id", None) or getattr(artist, "id", None)
                if aid is not None:
                    missing_ids.append(str(aid))
        if missing_ids:
            for i in range(0, len(missing_ids), 100):
                chunk = missing_ids[i:i + 100]
                fetched = self._call(
                    "догрузка дизлайкнутых исполнителей",
                    lambda chunk=chunk: self.client.artists(chunk),
                )
                artists.extend(a for a in (fetched or []) if a is not None)
        log.info("Дизлайкнутых исполнителей: %d за %.2f с", len(artists), time.time() - started)
        return [SearchItem("artist", a) for a in artists]

    def liked_playlists(self):
        """Лайкнутые плейлисты."""
        started = time.time()
        log.info("Запрашиваю лайкнутые плейлисты")
        likes = self._call(
            "понравившиеся плейлисты", lambda: self.client.users_likes_playlists()
        )
        result = []
        for item in likes or []:
            playlist = getattr(item, "playlist", None) or item
            if playlist is not None and getattr(playlist, "kind", None) is not None:
                result.append(SearchItem("playlist", playlist))
        log.info("Лайкнутых плейлистов: %d за %.2f с", len(result), time.time() - started)
        return result

    def resolve_url(self, text):
        """Загрузить объект по ссылке Яндекс Музыки любого домена."""
        parsed = parse_music_url(text)
        if not parsed:
            return None
        kind, ident = parsed
        log.info("Открываю ссылку Яндекс Музыки: вид=%s, id=%r", kind, ident)
        if kind == "track":
            raw = self._call("трек по ссылке", lambda: self.client.tracks([ident]))
            if not raw and ":" in str(ident):
                raw = self._call(
                    "трек по ссылке",
                    lambda: self.client.tracks([str(ident).split(":")[0]]),
                )
            if not raw or raw[0] is None:
                raise RuntimeError("Трек по ссылке не найден")
            return raw[0]
        if kind == "album":
            album = self._call("альбом по ссылке", lambda: self.client.albums_with_tracks(ident))
            if album is None or getattr(album, "error", None):
                raw = self._call("альбом по ссылке", lambda: self.client.albums([ident]))
                album = raw[0] if raw else None
            if album is None or getattr(album, "error", None):
                raise RuntimeError("Альбом по ссылке не найден")
            return SearchItem(album_kind(album), album)
        if kind == "artist":
            raw = self._call("исполнитель по ссылке", lambda: self.client.artists([ident]))
            artist = raw[0] if raw else None
            if artist is None:
                brief = self._call(
                    "исполнитель по ссылке",
                    lambda: self.client.artists_brief_info(ident),
                )
                artist = getattr(brief, "artist", None)
            if artist is None:
                raise RuntimeError("Исполнитель по ссылке не найден")
            return SearchItem("artist", artist)
        if kind == "user_playlist":
            user_id, pl_kind = ident
            playlist = self._call(
                "плейлист по ссылке",
                lambda: self.client.users_playlists(pl_kind, user_id=user_id),
            )
            if isinstance(playlist, list):
                playlist = playlist[0] if playlist else None
            if playlist is None:
                raise RuntimeError("Плейлист по ссылке не найден")
            return SearchItem("playlist", playlist)
        if kind == "playlist_uuid":
            playlist = self._call(
                "плейлист по ссылке",
                lambda: self.client.playlist(ident),
            )
            if playlist is None:
                raise RuntimeError("Плейлист по ссылке не найден")
            return SearchItem("playlist", playlist)
        return None

    def search_tracks_page(self, query, page=0):
        """Получить одну страницу раздела «Треки» в порядке Яндекса."""
        started = time.time()
        log.info("Поиск «%s», страница %d", query, page)
        found = self._call(
            "поиск",
            lambda: self.client.search(query, type_="track", page=page),
        )
        if not found or not found.tracks:
            log.warning("Поиск «%s» страница %d: пусто за %.2f с", query, page, time.time() - started)
            return [], 0, page
        log.debug(
            "Поиск «%s» страница %d: получено %d, всего %s, за %.2f с",
            query,
            page,
            len(found.tracks.results or []),
            getattr(found.tracks, "total", None),
            time.time() - started,
        )
        results = list(found.tracks.results or [])
        return results, int(found.tracks.total or 0), int(found.page or page)

    def search_tracks(self, query, limit=100):
        """Совместимый вызов: получить результаты первой страницы."""
        results, _total, _page = self.search_tracks_page(query, page=0)
        return results[:limit]

    def search_page(self, query, kind="all", page=0):
        """Одна страница поиска нужного вида: (элементы, есть_ещё, страница).

        Треки и выпуски приходят как есть, остальное — как SearchItem.
        """
        started = time.time()
        log.info("Поиск «%s» (%s), страница %d", query, kind, page)
        blocks = {
            "track": ("track", "tracks"),
            "artist": ("artist", "artists"),
            "album": ("album", "albums"),
            "playlist": ("playlist", "playlists"),
            "podcast": ("podcast", "podcasts"),
            "book": ("podcast", "podcasts"),
        }
        if kind == "all":
            found = self._call(
                "поиск", lambda: self.client.search(query, type_="all", page=page)
            )
            entries = []
            more = False
            best = getattr(found, "best", None) if found else None
            if best is not None:
                entries.append(_search_entry(getattr(best, "type", None), getattr(best, "result", None)))
            order = (
                ("track", "tracks"),
                ("artist", "artists"),
                ("album", "albums"),
                ("playlist", "playlists"),
                ("podcast", "podcasts"),
                ("podcast_episode", "podcast_episodes"),
            )
            for block_kind, field in order:
                block = getattr(found, field, None) if found else None
                if block is None:
                    continue
                more = more or _block_more(block, page)
                for obj in block.results or []:
                    entries.append(_search_entry(block_kind, obj))
            entries = [entry for entry in entries if entry is not None]
            log.debug(
                "Поиск «%s» (всё) страница %d: %d элементов за %.2f с, дальше %s",
                query, page, len(entries), time.time() - started, more,
            )
            return entries, more, page

        type_, field = blocks.get(kind, ("track", "tracks"))
        for _attempt in range(SEARCH_EMPTY_PAGES):
            found = self._call(
                "поиск", lambda page=page: self.client.search(query, type_=type_, page=page)
            )
            block = getattr(found, field, None) if found else None
            if block is None or not block.results:
                log.info("Поиск «%s» (%s) страница %d: пусто", query, kind, page)
                return [], False, page
            more = _block_more(block, page)
            entries = [_search_entry(type_, obj) for obj in block.results]
            entries = [entry for entry in entries if entry is not None]
            if kind == "book":
                entries = [e for e in entries if getattr(e, "kind", None) == "book"]
            elif kind == "podcast":
                entries = [e for e in entries if getattr(e, "kind", None) == "podcast"]
            if entries or not more:
                log.debug(
                    "Поиск «%s» (%s) страница %d: %d элементов из %s за %.2f с",
                    query, kind, page, len(entries), block.total, time.time() - started,
                )
                return entries, more, page
            page += 1
        return [], more, page

    def album_with_tracks(self, album_id):
        """Получить объект альбома и плоский список его треков с привязанным альбомом."""
        started = time.time()
        log.info("Открываю альбом %s", album_id)
        album = self._call("альбом", lambda: self.client.albums_with_tracks(album_id))
        tracks = []
        for volume in getattr(album, "volumes", None) or []:
            for track in volume:
                if track is not None:
                    if not getattr(track, "albums", None) and album is not None:
                        try:
                            track.albums = [album]
                        except Exception:
                            pass
                    tracks.append(track)
        log.info(
            "Альбом %s: %d треков за %.2f с", album_id, len(tracks), time.time() - started
        )
        return album, tracks

    def album_tracks(self, album_id):
        """Все треки альбома, подкаста или книги по порядку дисков."""
        _album, tracks = self.album_with_tracks(album_id)
        return tracks

    def artist_popular_tracks(self, artist_id, limit=100):
        """Популярные треки исполнителя, как Яндекс их сортирует."""
        log.info("Популярные треки исполнителя %s", artist_id)
        found = self._call(
            "треки исполнителя",
            lambda: self.client.artists_tracks(artist_id, page=0, page_size=limit),
        )
        return list(getattr(found, "tracks", None) or [])

    def artist_all_tracks(self, artist_id):
        """Все треки исполнителя, страницами по сто."""
        started = time.time()
        tracks = []
        page = 0
        while True:
            found = self._call(
                "все треки исполнителя",
                lambda page=page: self.client.artists_tracks(
                    artist_id, page=page, page_size=ARTIST_PAGE_SIZE
                ),
            )
            batch = list(getattr(found, "tracks", None) or [])
            tracks.extend(batch)
            pager = getattr(found, "pager", None)
            total = int(getattr(pager, "total", 0) or 0)
            page += 1
            if not batch or len(tracks) >= total or page >= ARTIST_PAGE_LIMIT:
                break
        log.info(
            "Все треки исполнителя %s: %d за %.2f с",
            artist_id, len(tracks), time.time() - started,
        )
        return tracks

    def _artist_albums(self, what, method, artist_id):
        """Все релизы исполнителя одного вида, новые сверху."""
        albums = []
        page = 0
        while True:
            found = self._call(
                what,
                lambda page=page: method(
                    artist_id, page=page, page_size=ARTIST_PAGE_SIZE, sort_by="year"
                ),
            )
            batch = list(getattr(found, "albums", None) or [])
            albums.extend(batch)
            pager = getattr(found, "pager", None)
            total = int(getattr(pager, "total", 0) or 0)
            page += 1
            if not batch or len(albums) >= total or page >= ARTIST_PAGE_LIMIT:
                break
        return albums

    def artist_page(self, artist_id):
        """Страница исполнителя, как в Яндексе: популярные треки, все треки,
        альбомы, синглы, сборники с участием и похожие исполнители."""
        started = time.time()
        log.info("Открываю страницу исполнителя %s", artist_id)
        brief = self._call(
            "страница исполнителя", lambda: self.client.artists_brief_info(artist_id)
        )
        artist = getattr(brief, "artist", None)
        name = getattr(artist, "name", None) or "Исполнитель"
        entries = list(getattr(brief, "popular_tracks", None) or [])
        popular = len(entries)
        if artist is not None:
            entries.append(SearchItem(
                "artist_tracks", artist,
                line=name,
            ))
        try:
            direct = self._artist_albums(
                "альбомы исполнителя", self.client.artists_direct_albums, artist_id
            )
        except Exception as exc:
            log.warning("Альбомы исполнителя не загрузились:\n%s", debug.exception_details(exc))
            direct = list(getattr(brief, "albums", None) or [])
        singles = [a for a in direct if getattr(a, "type", None) == "single"]
        albums = [a for a in direct if getattr(a, "type", None) != "single"]
        entries.extend(SearchItem(album_kind(a), a) for a in albums)
        entries.extend(SearchItem(album_kind(a), a, label="Сингл") for a in singles)
        try:
            also = self._artist_albums(
                "сборники с исполнителем", self.client.artists_also_albums, artist_id
            )
        except Exception as exc:
            log.warning("Сборники исполнителя не загрузились:\n%s", debug.exception_details(exc))
            also = list(getattr(brief, "also_albums", None) or [])
        entries.extend(SearchItem(album_kind(a), a, label="Сборник") for a in also)
        similar = list(getattr(brief, "similar_artists", None) or [])
        entries.extend(SearchItem("artist", a, label="Похожий исполнитель") for a in similar)
        parts = []
        if popular:
            parts.append("%d популярных" % popular)
        if albums:
            parts.append(counted(len(albums), "альбом", "альбома", "альбомов"))
        if singles:
            parts.append(counted(len(singles), "сингл", "сингла", "синглов"))
        if also:
            parts.append(counted(len(also), "сборник", "сборника", "сборников"))
        log.info(
            "Страница исполнителя %s: %s за %.2f с",
            artist_id, ", ".join(parts), time.time() - started,
        )
        return {
            "entries": entries,
            "mixed": True,
            "plain": False,
            "status": "Исполнитель: %s, %s" % (name, ", ".join(parts) or "пусто"),
        }

    def album_page(self, album_id):
        """Страница альбома: треки по порядку дисков, в конце его исполнители."""
        started = time.time()
        log.info("Открываю страницу альбома %s", album_id)
        album, tracks = self.album_with_tracks(album_id)
        kind = album_kind(album) if album is not None else "album"
        title = full_title(album)
        entries = list(tracks)
        if kind == "album":
            rel_title = album_type_title(album)
            gen_map = {"Сингл": "Исполнитель сингла", "Сборник": "Исполнитель сборника"}
            artist_label = gen_map.get(rel_title, "Исполнитель альбома")
            artists = [a for a in getattr(album, "artists", None) or [] if getattr(a, "id", None)]
            entries.extend(
                SearchItem("artist", a, label=artist_label) for a in artists
            )
            names = ", ".join(a.name for a in artists if getattr(a, "name", None))
            parts = ["%s - %s" % (names, title) if names else title]
            if getattr(album, "year", None):
                parts.append(str(album.year))
            if getattr(album, "genre", None):
                parts.append("жанр " + album.genre)
            labels = [
                l if isinstance(l, str) else getattr(l, "name", None)
                for l in getattr(album, "labels", None) or []
            ]
            labels = [l for l in labels if l]
            if labels:
                parts.append("лейбл " + ", ".join(labels))
            parts.append("%d аудио" % len(tracks))
            if len(getattr(album, "volumes", None) or []) > 1:
                parts.append(counted(len(album.volumes), "диск", "диска", "дисков"))
            total_ms = sum(getattr(t, "duration_ms", 0) or 0 for t in tracks)
            if total_ms:
                minutes = int(total_ms / 60000)
                if minutes >= 60:
                    parts.append("длительность %d ч %d мин" % (minutes // 60, minutes % 60))
                else:
                    parts.append("длительность %d мин" % max(minutes, 1))
            status = "%s: %s" % (rel_title, ", ".join(parts))
        else:
            status = "%s: %s, %d аудио" % (ENTRY_TITLES.get(kind, ""), title, len(tracks))
        log.info(
            "Альбом %s: %d треков за %.2f с", album_id, len(tracks), time.time() - started
        )
        return {
            "entries": entries,
            "mixed": False,
            "plain": kind in ("podcast", "book"),
            "status": status,
            "empty": not tracks,
            "album": album,
        }

    def open_page(self, item):
        """Что показать по Enter на найденном или по переходу из меню трека."""
        obj = item.obj
        if item.kind == "chart":
            tracks = self.chart_tracks(obj)
            return {
                "entries": tracks,
                "mixed": False,
                "plain": False,
                "status": "Чарт: %s, %d аудио" % (item.line, len(tracks)),
                "empty": not tracks,
            }
        if item.kind == "artist":
            return self.artist_page(obj.id)
        if item.kind == "artist_tracks":
            tracks = self.artist_all_tracks(obj.id)
            return {
                "entries": tracks, "mixed": False, "plain": False,
                "status": "Все треки: %s, %d аудио" % (getattr(obj, "name", ""), len(tracks)),
                "empty": not tracks,
            }
        if item.kind == "playlist":
            tracks = self.open_search_item(item)
            return {
                "entries": tracks, "mixed": False, "plain": False,
                "status": "Плейлист: %s, %d аудио" % (item.line, len(tracks)),
                "empty": not tracks,
                "playlist": obj,
            }
        return self.album_page(obj.id)

    def open_search_item(self, item):
        """Треки найденного элемента для показа списком."""
        obj = item.obj
        if item.kind == "artist":
            return self.artist_popular_tracks(obj.id)
        if item.kind == "playlist":
            owner = getattr(getattr(obj, "owner", None), "uid", None) or getattr(obj, "uid", None)
            kind = getattr(obj, "kind", None)
            if kind is not None and owner is not None:
                return self.playlist_tracks(kind, user_id=owner)
            uuid_ = getattr(obj, "playlist_uuid", None)
            if uuid_:
                playlist = self._call("плейлист по uuid", lambda: self.client.playlist(uuid_))
                return self._tracks_from_short(
                    getattr(playlist, "tracks", None), what="плейлист"
                )
            if getattr(obj, "tracks", None):
                return self._tracks_from_short(obj.tracks, what="плейлист")
            return self.playlist_tracks(kind, user_id=owner)
        return self.album_tracks(obj.id)

    # ── плейлисты, чарт, рекомендации ──
    def _tracks_from_short(self, shorts, what="список"):
        """Развернуть короткие записи в полноценные треки, догружая пачками."""
        items = list(shorts or [])
        result = [getattr(item, "track", None) for item in items]
        missing = [i for i, track in enumerate(result) if track is None]
        if missing:
            log.debug(
                "В «%s» без данных %d треков из %d", what, len(missing), len(items)
            )
        for start in range(0, len(missing), 100):
            positions = missing[start:start + 100]
            ids = []
            for position in positions:
                item = items[position]
                ids.append(
                    str(getattr(item, "id", None) or getattr(item, "track_id", None))
                )
            raw = self._call(
                "порция треков (%s)" % what,
                lambda ids=ids: self.client.tracks(ids),
            )
            found = index_tracks(raw)
            for position, track_id in zip(positions, ids):
                track = found.get(track_id) or found.get(track_id.split(":")[0])
                if track is not None:
                    result[position] = track
        return [track for track in result if track]

    def own_playlists(self):
        """Только собственные плейлисты пользователя."""
        playlists = self._call(
            "свои плейлисты", lambda: self.client.users_playlists_list()
        )
        result = list(playlists or [])
        for pl in result:
            try:
                pl._is_own = True
            except Exception:
                pass
        return result

    def is_own_playlist(self, playlist):
        """Принадлежит ли плейлист текущему пользователю."""
        if playlist is None:
            return False
        if getattr(playlist, "_is_own", None) is not None:
            return bool(playlist._is_own)
        uid = self.user_id()
        owner_uid = getattr(getattr(playlist, "owner", None), "uid", None) or getattr(playlist, "uid", None)
        if uid is not None and owner_uid is not None:
            return str(uid) == str(owner_uid)
        return owner_uid is None and getattr(playlist, "kind", None) is not None

    def create_playlist(self, title, visibility="private"):
        """Создать новый плейлист в аккаунте пользователя."""
        title = (title or "").strip() or "Новый плейлист"
        log.info("Создаю плейлист «%s» (%s)", title, visibility)
        pl = self._call(
            "создание плейлиста",
            lambda: self.client.users_playlists_create(title, visibility=visibility),
        )
        if pl is not None:
            try:
                pl._is_own = True
            except Exception:
                pass
        return pl

    def add_tracks_to_playlist(self, kind, tracks):
        """Добавить один или несколько треков в свой плейлист."""
        from yandex_music.utils.json_backend import get_default_json_backend

        uid = self.user_id()
        playlist = self._call(
            "ревизия плейлиста",
            lambda: self.client.users_playlists(kind, user_id=uid),
        )
        if isinstance(playlist, list):
            playlist = playlist[0] if playlist else None
        revision = getattr(playlist, "revision", None) or 1
        items = []
        for track in tracks or []:
            tid = getattr(track, "id", None)
            if tid is None:
                continue
            tid_str = str(tid).split(":")[0]
            albums = getattr(track, "albums", None) or []
            aid = getattr(albums[0], "id", None) if albums else None
            if aid is None and ":" in str(getattr(track, "track_id", "") or ""):
                aid = str(track.track_id).split(":", 1)[1]
            entry = {"id": tid_str}
            if aid is not None:
                entry["albumId"] = aid
            items.append(entry)
        if not items:
            return None
        diff = get_default_json_backend().dumps(
            [{"op": "insert", "at": 0, "tracks": items}]
        )
        log.info(
            "Добавляю %d треков в плейлист %s (ревизия %s)",
            len(items), kind, revision,
        )
        return self._call(
            "добавление в плейлист",
            lambda: self.client.users_playlists_change(
                kind, diff, revision=revision, user_id=uid
            ),
        )

    def _playlist_revision(self, kind):
        """Текущая ревизия своего плейлиста перед правкой."""
        uid = self.user_id()
        playlist = self._call(
            "ревизия плейлиста",
            lambda: self.client.users_playlists(kind, user_id=uid),
        )
        if isinstance(playlist, list):
            playlist = playlist[0] if playlist else None
        return uid, getattr(playlist, "revision", None) or 1

    def account_settings(self):
        """Настройки аккаунта Яндекса, включая скрытые от библиотеки поля."""
        return self._call(
            "настройки аккаунта",
            lambda: self.client._request.get(
                "%s/account/settings" % self.client.base_url
            ),
        )

    def set_less_ai_content(self, enabled):
        """Реже ставить музыку, созданную ИИ, в рекомендации и Мою волну."""
        value = "true" if enabled else "false"
        log.info("Меньше ИИ-контента: %s", value)
        return self._call(
            "настройка ИИ-контента",
            lambda: self.client._request.post(
                "%s/account/settings" % self.client.base_url,
                {"aiContentReductionEnabled": value},
            ),
        )

    def rename_playlist(self, playlist, title):
        """Переименовать свой плейлист."""
        kind = getattr(playlist, "kind", None)
        title = (title or "").strip()
        if kind is None or not title:
            return None
        uid = self.user_id()
        log.info("Переименовываю плейлист %s в «%s»", kind, title)
        updated = self._call(
            "переименование плейлиста",
            lambda: self.client.users_playlists_name(kind, title, user_id=uid),
        )
        if updated is not None:
            try:
                updated._is_own = True
            except Exception:
                pass
        return updated

    def delete_playlist(self, playlist):
        """Удалить свой плейлист."""
        kind = getattr(playlist, "kind", None)
        if kind is None:
            return False
        uid = self.user_id()
        log.info("Удаляю плейлист %s", kind)
        return self._call(
            "удаление плейлиста",
            lambda: self.client.users_playlists_delete(kind, user_id=uid),
        )

    def remove_track_from_playlist(self, playlist, index):
        """Убрать трек из своего плейлиста по его позиции."""
        from yandex_music.utils.json_backend import get_default_json_backend

        kind = getattr(playlist, "kind", None)
        if kind is None or index is None or index < 0:
            return None
        uid, revision = self._playlist_revision(kind)
        diff = get_default_json_backend().dumps(
            [{"op": "delete", "from": int(index), "to": int(index) + 1}]
        )
        log.info(
            "Удаляю трек с позиции %d из плейлиста %s (ревизия %s)",
            index, kind, revision,
        )
        updated = self._call(
            "удаление из плейлиста",
            lambda: self.client.users_playlists_change(
                kind, diff, revision=revision, user_id=uid
            ),
        )
        if updated is not None:
            try:
                updated._is_own = True
            except Exception:
                pass
        return updated

    def upload_track_to_playlist(self, kind, file_path, on_status=None):
        """Загрузить свой аудиофайл в плейлист через закрытый метод загрузчика Яндекса."""
        import urllib.parse

        if not os.path.isfile(file_path):
            raise RuntimeError("Файл не найден: %s" % file_path)
        uid = self.user_id()
        if not uid:
            raise RuntimeError("Не удалось определить идентификатор аккаунта")
        filename = os.path.basename(file_path)
        playlist_id = "%s:%s" % (uid, kind)
        query = urllib.parse.urlencode({
            "uid": str(uid),
            "playlist-id": playlist_id,
            "path": filename,
        })
        loader_url = "%s/loader/upload-url?%s" % (self.client.base_url, query)
        log.info("Запрашиваю адрес загрузчика для «%s» в плейлист %s", filename, playlist_id)
        if on_status:
            on_status("Запрашиваю адрес загрузчика: %s" % filename)
        info = self._call(
            "адрес загрузчика",
            lambda: self.client._request.post(loader_url),
        )
        if not isinstance(info, dict):
            raise RuntimeError("Неожиданный ответ загрузчика Яндекса: %r" % (info,))
        post_target = info.get("post_target") or info.get("post-target")
        ugc_id = info.get("ugc_track_id") or info.get("ugc-track-id")
        poll_url = info.get("poll_result") or info.get("poll-result")
        log.info(
            "Адрес загрузчика получен: ugc_id=%r, post_target=%s",
            ugc_id, (post_target or "")[:120],
        )
        if not post_target:
            raise RuntimeError("Яндекс не выдал ссылку для отправки файла")
        if on_status:
            on_status("Отправляю файл: %s" % filename)
        ext = os.path.splitext(filename)[1].lower()
        mimes = {
            ".mp3": "audio/mpeg",
            ".flac": "audio/flac",
            ".aac": "audio/aac",
            ".m4a": "audio/mp4",
            ".ogg": "audio/ogg",
            ".wav": "audio/wav",
        }
        mime = mimes.get(ext, "application/octet-stream")
        session = getattr(self.client._request, "_session", None) or requests
        headers = dict(getattr(self.client._request, "headers", None) or {})
        headers.pop("Content-Type", None)
        headers.pop("content-type", None)
        with open(file_path, "rb") as fp:
            response = session.post(
                post_target,
                files={"file": (filename, fp, mime)},
                headers=headers,
                timeout=(15, 300),
            )
        log.info(
            "Ответ загрузчика на «%s»: код %s, тело %s",
            filename, response.status_code, (response.text or "")[:300],
        )
        response.raise_for_status()
        if not ugc_id:
            return True
        if on_status:
            on_status("Обработка на сервере: %s" % filename)
        tracks_url = "%s/tracks" % self.client.base_url
        for attempt in range(1, 16):
            time.sleep(2)
            try:
                res = self.client._request.post(
                    tracks_url,
                    {
                        "trackIds": str(ugc_id),
                        "removeDuplicates": "false",
                        "withProgress": "true",
                    },
                )
            except Exception as exc:
                log.debug("Опрос обработки %s (попытка %d): %s", ugc_id, attempt, exc)
                if poll_url:
                    try:
                        r = session.get(poll_url, headers=headers, timeout=15)
                        log.debug("Опрос poll-result: %s %s", r.status_code, (r.text or "")[:200])
                    except Exception:
                        pass
                continue
            items = res if isinstance(res, list) else (res.get("result") if isinstance(res, dict) else None)
            log.debug("Состояние обработки %s (попытка %d): %r", ugc_id, attempt, items)
            if isinstance(items, list) and items:
                first = items[0] if isinstance(items[0], dict) else {}
                state = first.get("state")
                if state and state != "processing":
                    log.info("Трек «%s» обработан, состояние: %s", filename, state)
                    return True
                if (
                    len(items) > 1
                    or first.get("available") is True
                    or first.get("matched_track")
                    or first.get("matchedTrack")
                ):
                    log.info("Трек «%s» обработан и распознан", filename)
                    return True
        log.info("Файл «%s» загружен, обработка продолжается на сервере", filename)
        return True

    def track_lyrics(self, track):
        """Получить текст песни для трека (обычный или LRC с очисткой таймкодов)."""
        from yandex_music.exceptions import NotFoundError

        track = self._own(track)
        tid = getattr(track, "id", None)
        if tid is None:
            return ""
        tid_str = str(tid).split(":")[0]
        log.info("Запрашиваю текст песни для трека %s", tid_str)
        for fmt in ("TEXT", "LRC"):
            try:
                info = self._call(
                    "текст песни (%s)" % fmt,
                    lambda fmt=fmt: self.client.tracks_lyrics(tid_str, format_=fmt),
                )
            except AuthExpiredError:
                raise
            except NotFoundError:
                log.debug("Текст трека %s в формате %s не найден", tid_str, fmt)
                continue
            except Exception as exc:
                log.warning("Запрос текста (%s) для %s не удался: %s", fmt, tid_str, exc)
                continue
            if info is not None and getattr(info, "download_url", None):
                try:
                    text = self._call("скачивание текста песни", info.fetch_lyrics)
                except Exception as exc:
                    log.warning("Скачивание текста по ссылке не удалось: %s", exc)
                    continue
                if fmt == "LRC":
                    text = strip_lrc_timestamps(text)
                else:
                    text = (text or "").strip()
                if text:
                    return text
        try:
            supp = self._call(
                "дополнение к треку",
                lambda: self.client.track_supplement(tid_str),
            )
            lyrics = getattr(supp, "lyrics", None)
            full = getattr(lyrics, "full_lyrics", None) if lyrics else None
            if full:
                return strip_lrc_timestamps(full)
        except Exception as exc:
            log.debug("Текст из дополнения к треку %s не получен: %s", tid_str, exc)
        return ""

    def playlists_collection(self):
        """Свои плейлисты и понравившиеся чужие плейлисты по отдельности."""
        own_list = self.own_playlists()
        my_uid = self.user_id()
        seen = {
            (
                str(
                    getattr(getattr(p, "owner", None), "uid", None)
                    or getattr(p, "uid", None)
                    or my_uid
                    or ""
                ),
                str(getattr(p, "kind", None) or ""),
            )
            for p in own_list
        }
        liked_list = []
        try:
            likes = self._call(
                "понравившиеся плейлисты", lambda: self.client.users_likes_playlists()
            )
        except Exception as exc:
            log.warning(
                "Понравившиеся плейлисты не загрузились:\n%s",
                debug.exception_details(exc),
            )
            likes = []
        for like in likes or []:
            playlist = getattr(like, "playlist", None) or like
            if playlist is None or getattr(playlist, "kind", None) is None:
                continue
            owner_uid = getattr(getattr(playlist, "owner", None), "uid", None) or getattr(
                playlist, "uid", None
            )
            key = (str(owner_uid or ""), str(getattr(playlist, "kind", None) or ""))
            if key in seen:
                continue
            seen.add(key)
            try:
                playlist._is_own = bool(
                    my_uid is not None
                    and owner_uid is not None
                    and str(my_uid) == str(owner_uid)
                )
            except Exception:
                pass
            liked_list.append(playlist)
        log.info(
            "Плейлистов: свои %d, понравившиеся %d", len(own_list), len(liked_list)
        )
        return own_list, liked_list

    def user_playlists(self):
        """Свои и понравившиеся плейлисты единым списком."""
        own_list, liked_list = self.playlists_collection()
        return own_list + liked_list

    def playlist_tracks(self, kind, user_id=None):
        """Треки одного плейлиста, свои и чужие."""
        started = time.time()
        log.info("Загружаю плейлист %s пользователя %s", kind, user_id or "своего")
        playlist = self._call(
            "плейлист",
            lambda: self.client.users_playlists(kind, user_id=user_id),
        )
        if isinstance(playlist, list):
            playlist = playlist[0] if playlist else None
        if playlist is None:
            log.warning("Плейлист %s не найден", kind)
            return []
        tracks = self._tracks_from_short(
            getattr(playlist, "tracks", None), what="плейлист"
        )
        log.info(
            "Плейлист %s: %d треков за %.2f с", kind, len(tracks), time.time() - started
        )
        return tracks

    def chart_tracks(self, kind="russia"):
        """Треки чарта Яндекса."""
        started = time.time()
        log.info("Загружаю чарт «%s»", kind)
        info = self._call("чарт", lambda: self.client.chart(kind))
        chart = getattr(info, "chart", None)
        tracks = self._tracks_from_short(getattr(chart, "tracks", None), what="чарт")
        log.info(
            "Чарт «%s»: %d треков за %.2f с", kind, len(tracks), time.time() - started
        )
        return tracks

    def wave_tracks(self, session_id=None, queue=None):
        """Порция треков «Моей волны» через сессию радио.

        Без номера сессии открываю новую, с номером прошу у неё продолжение.
        Очередь — уже полученные треки, чтобы Яндекс их не повторял.
        Возвращаю «треки, метка порции, номер сессии».
        """
        started = time.time()
        queue = list(queue or [])
        log.info(
            "Запрашиваю «Мою волну», сессия %s, в очереди %d",
            session_id or "новая", len(queue),
        )

        def request():
            sid = session_id
            answer = None
            if sid:
                answer = self.client.rotor_session_tracks(sid, queue=queue or None)
                if answer is None or getattr(answer, "unknown_session", False):
                    log.info("Сессия волны %s устарела, открываю новую", sid)
                    answer = None
                    sid = None
            if answer is None:
                answer = self.client.rotor_session_new(
                    WAVE_STATION, queue=queue or None,
                    include_tracks_in_response=True,
                )
                sid = getattr(answer, "radio_session_id", None)
            batch_id = getattr(answer, "batch_id", None)
            sequence = getattr(answer, "sequence", None) or []
            result = []
            raw = [getattr(item, "track", None) for item in sequence]
            raw = [t for t in raw if t is not None]
            # Если волна пришлёт треки без исполнителей, догружаю их все
            # одним запросом и сопоставляю по номеру трека.
            need = [str(t.track_id or t.id) for t in raw
                    if getattr(t, "artists", None) is None]
            full = {}
            if need:
                try:
                    full = index_tracks(self.client.tracks(need))
                except Exception as exc:
                    log.debug("Треки волны целиком не догружены: %s", exc)
            for t in raw:
                if getattr(t, "artists", None) is None:
                    key = str(t.track_id or t.id)
                    t = full.get(key) or full.get(key.split(":")[0]) or t
                result.append(t)
            return result, batch_id, sid

        tracks, batch_id, sid = self._call("моя волна", request)
        log.info(
            "«Моя волна»: %d треков за %.2f с, порция %s, сессия %s",
            len(tracks),
            time.time() - started,
            batch_id,
            sid,
        )
        return tracks, batch_id, sid

    def wave_feedback(self, session_id, batch_id, event, track=None,
                      from_=None, seconds=None):
        """Сказать сессии волны, что происходит: началась, доиграла, пропущена.

        Без этого лента не подстраивается под вкус. Ошибки отклика не должны
        мешать слушать, поэтому молча уходим в журнал.
        """
        if not session_id:
            log.debug("Отклик «%s» не отправлен: нет сессии волны", event)
            return False
        track_id = None
        if track is not None:
            track_id = wave_track_id(track)
        c = self.client
        try:
            if event == "radioStarted":
                return bool(self._call("старт волны", lambda: c.rotor_session_feedback_radio_started(
                    session_id, batch_id=batch_id, from_=from_)))
            if event == "trackStarted":
                return bool(self._call("отклик волны", lambda: c.rotor_session_feedback_track_started(
                    session_id, track_id, batch_id=batch_id)))
            if event == "trackFinished":
                return bool(self._call("отклик волны", lambda: c.rotor_session_feedback_track_finished(
                    session_id, track_id, int(seconds or 0), batch_id=batch_id)))
            if event == "skip":
                return bool(self._call("отклик волны", lambda: c.rotor_session_feedback_skip(
                    session_id, track_id, int(seconds or 0), batch_id=batch_id)))
            log.debug("Неизвестный отклик волны «%s»", event)
            return False
        except Exception as exc:
            log.debug("Отклик «%s» волны не прошёл: %s", event, exc)
            return False

    def play_report(self, track, from_, play_id, playlist_id=None,
                    length=0, total=0, end=0):
        """Отчёт о прослушивании: так трек попадает в историю и рекомендации.

        Шлётся в начале трека и при его окончании или переключении, как
        делают официальные клиенты. Ошибка отчёта не должна мешать слушать.
        """
        track_id = getattr(track, "id", None)
        albums = getattr(track, "albums", None) or []
        album_id = getattr(albums[0], "id", None) if albums else None
        if track_id is None or album_id is None:
            log.debug("Отчёт о прослушивании не отправлен: нет id трека или альбома")
            return False
        now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        try:
            return bool(self._call(
                "отчёт о прослушивании",
                lambda: self.client.play_audio(
                    track_id=track_id,
                    from_=from_,
                    album_id=album_id,
                    playlist_id=playlist_id,
                    play_id=play_id,
                    timestamp=now,
                    client_now=now,
                    track_length_seconds=int(length),
                    total_played_seconds=round(float(total), 2),
                    end_position_seconds=round(float(end), 2),
                ),
                attempts=2,
            ))
        except Exception as exc:
            log.debug("Отчёт о прослушивании не прошёл: %s", exc)
            return False

    def personal_playlists(self):
        """Подборки дня: Плейлист дня, Премьера, Дежавю и прочие."""
        log.info("Запрашиваю подборки дня")
        result = []
        for playlist_id in PERSONAL_PLAYLISTS:
            try:
                generated = self._call(
                    "подборка %s" % playlist_id,
                    lambda pid=playlist_id: self.client.playlists_personal(pid),
                )
            except AuthExpiredError:
                raise
            except Exception as exc:
                log.warning("Подборка %s не получена: %s", playlist_id, exc)
                continue
            data = getattr(generated, "data", None)
            if data is not None and getattr(data, "kind", None) is not None:
                try:
                    data._is_own = False
                except Exception:
                    pass
                result.append(data)
            else:
                log.info("Подборки %s сейчас нет", playlist_id)
        log.info("Подборок дня: %d", len(result))
        return result

    def _own(self, track):
        """Привязать трек к текущему входу: после обновления токена старый
        клиент внутри трека отвечает отказом."""
        try:
            track.client = self.client
        except Exception:
            pass
        return track

    def stream_url(self, track, quality=None):
        """Прямая ссылка на поток в выбранном качестве или ближайшем ниже."""
        return self.stream_link(track, quality)[0]

    def stream_link(self, track, quality=None):
        """Ссылка на поток и заметка, если выбранного формата не нашлось."""
        log.debug(
            "Нужна ссылка на поток для трека %s, качество %s",
            getattr(track, "id", None),
            quality_title(quality or DEFAULT_QUALITY),
        )
        variant = self._call(
            "ссылка на поток",
            lambda: first_variant(self.client, self._own(track), quality),
        )
        url = self._call("ссылка на поток", lambda: variant.links()[0])
        return url, switch_note(quality or DEFAULT_QUALITY, variant.key, track=track)

    def track_info(self, track):
        """Сведения о треке: метаданные Яндекса и список доступных форматов."""
        log.info("Собираю сведения о треке %s", getattr(track, "id", None))
        meta = collect_meta(self._own(track), self.client)
        try:
            found = self._call(
                "сведения о треке",
                lambda: list(quality_variants(self.client, self._own(track))),
            )
        except Exception as exc:
            log.error(
                "Форматы трека не получены:\n%s", debug.exception_details(exc)
            )
            meta["variants"] = []
            meta["variants_error"] = str(exc)
            return meta
        meta["variants"] = [quality_title(variant.key) for variant in found]
        log.info("Форматы трека %s: %r", getattr(track, "id", None), found)
        return meta

    def download(self, track, folder, on_progress=None, quality=None, filename=None):
        """Скачать трек в выбранном качестве (или ближайшем ниже) с тегами."""
        started = time.time()
        reason, code = unavailable_reason(track)
        if reason:
            log.warning(
                "Трек %s пропущен без запросов: %s (код %s), данные трека: %s",
                getattr(track, "id", None),
                reason,
                code,
                debug.describe_track(track),
            )
            raise TrackUnavailableError(reason, code)
        log.info(
            "Скачиваю трек %s в папку %s", getattr(track, "id", None), folder
        )
        os.makedirs(folder, exist_ok=True)
        if filename:
            base = safe_filename(filename)
        else:
            artists, title = track_title(track)
            base = safe_filename("%s - %s" % (artists, title))

        def free_path(ext):
            path = os.path.join(folder, base + ext)
            counter = 2
            while os.path.exists(path):
                path = os.path.join(folder, "%s (%d)%s" % (base, counter, ext))
                counter += 1
            if counter > 2:
                log.warning("Такой файл уже был, беру имя: %s", path)
            return path

        path = os.path.join(folder, base + ".mp3")

        variants = self._call(
            "варианты скачивания",
            lambda: download_list(self.client, self._own(track), quality),
        )
        temporary_path = path + ".part"
        last_error = None
        tags_failed = False

        for number, variant in enumerate(variants, 1):
            tags_failed = False
            codec = variant.codec
            bitrate = variant.bitrate
            log.info(
                "Вариант %d из %d для трека %s: %r",
                number,
                len(variants),
                getattr(track, "id", None),
                variant,
            )
            try:
                links = self._call("ссылка на вариант", variant.links)
            except Exception as exc:
                last_error = exc
                log.error(
                    "Ссылку на вариант %r Яндекс не дал:\n%s",
                    variant,
                    debug.exception_details(exc),
                )
                continue
            fetched = None
            for mirror, url in enumerate(links, 1):
                log.debug(
                    "Ссылка %d из %d: длина %d, начало %s",
                    mirror,
                    len(links),
                    len(url or ""),
                    (url or "")[:120],
                )
                try:
                    fetched = self._call(
                        "получение файла",
                        lambda: fetch_to_file(url, temporary_path, on_progress),
                        attempts=2,
                        auth=False,
                    )
                    break
                except DownloadCancelled:
                    remove_part(temporary_path)
                    log.warning("Скачивание трека прервано по команде программы")
                    raise
                except Exception as exc:
                    last_error = exc
                    log.error(
                        "Вариант %r по ссылке %d не скачался за %.2f с:\n%s",
                        variant,
                        mirror,
                        time.time() - started,
                        debug.exception_details(exc),
                    )
                    remove_part(temporary_path)
            if fetched is None:
                continue
            downloaded, total = fetched

            try:
                kind = detect_audio(temporary_path)
            except Exception:
                kind = "mp3"
            if kind == "m4a" and mp4flac.is_flac_mp4(temporary_path):
                flac_path = temporary_path + ".flac"
                try:
                    remux_started = time.time()
                    mp4flac.remux(temporary_path, flac_path)
                    os.replace(flac_path, temporary_path)
                    kind = "flac"
                    log.debug("FLAC переложен в .flac за %.2f с", time.time() - remux_started)
                except Exception as exc:
                    remove_part(flac_path)
                    log.error(
                        "FLAC не переложен, сохраняю как m4a:\n%s",
                        debug.exception_details(exc),
                    )
            path = free_path("." + kind)
            log.debug("Целевой файл: %s, внутри %s, Яндекс назвал %s", path, kind, codec)
            try:
                tag_started = time.time()
                if kind == "flac":
                    write_flac_tags(temporary_path, track, self.client)
                elif kind == "m4a":
                    write_mp4_tags(temporary_path, track, self.client)
                else:
                    write_tags(temporary_path, track, self.client)
                log.debug("Теги записаны за %.2f с", time.time() - tag_started)
            except Exception as exc:
                log.error("Теги записать не удалось:\n%s", debug.exception_details(exc))
                tags_failed = True
            try:
                os.replace(temporary_path, path)
            except Exception as exc:
                last_error = exc
                log.error(
                    "Готовый файл не переименован:\n%s", debug.exception_details(exc)
                )
                remove_part(temporary_path)
                continue
            try:
                log.info(
                    "Файл сохранён: %s, вариант %s %s, размер %d байт, всего %.2f с",
                    path,
                    codec,
                    bitrate,
                    os.path.getsize(path),
                    time.time() - started,
                )
            except OSError as size_error:
                log.warning("Размер сохранённого файла не прочитан: %s", size_error)
            if on_progress:
                on_progress(downloaded, total)
            if tags_failed:
                return path, "Файл сохранён без тегов"
            return path

        log.error(
            "Ни один из %d вариантов трека %s не скачался за %.2f с: %s",
            len(variants),
            getattr(track, "id", None),
            time.time() - started,
            debug.describe_track(track),
        )
        if last_error is not None:
            raise last_error
        raise RuntimeError("Яндекс не отдал ни один формат этого трека")
