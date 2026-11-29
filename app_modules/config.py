# -*- coding: utf-8 -*-
"""Портативное хранение настроек и токена: всё только рядом с программой."""
import json
import os
import sys
import time

from . import debug

log = debug.get_logger("config")


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    # Модуль лежит в app_modules, а папка программы — на уровень выше, рядом с main.py.
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def data_dir():
    if getattr(sys, "frozen", False):
        return os.path.join(app_dir(), "data")
    return app_dir()


APP_DIR = app_dir()
SETTINGS_PATH = os.path.join(APP_DIR, "settings.json")
TOKEN_PATH = os.path.join(APP_DIR, "token.dat")
REFRESH_PATH = os.path.join(APP_DIR, "refresh.dat")
DATA_DIR = data_dir()
LIBMPV_PATH = os.path.join(DATA_DIR, "libmpv-2.dll")

DEFAULTS = {
    "volume": 70,
    "download_dir": os.path.join(APP_DIR, "Downloads"),
    "section": 0,
    "download_pause_ms": 400,
    "audio_device": "auto",
    "log_level": "normal",
    "tray_on_close": False,
    "shuffle_mode": "off",
    "play_quality": "flac",
    "download_quality": "flac",
    "notification_mode": "tray",
    "sections_schema": 2,
}


def load():
    os.makedirs(APP_DIR, exist_ok=True)
    data = dict(DEFAULTS)
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            data.update(saved)
            # Остатки старого обновления mpv больше не нужны.
            data.pop("mpv_tag", None)
            data.pop("check_mpv_updates", None)
            data.pop("media_keys", None)
            if saved.get("sections_schema") != 2:
                old_sec = saved.get("section", 0)
                sec_map = {0: 0, 1: 1, 2: 0, 3: 2, 4: 3, 5: 4, 6: 0}
                data["section"] = (
                    sec_map.get(old_sec, 0) if isinstance(old_sec, int) else 0
                )
                data["sections_schema"] = 2
            if not isinstance(data.get("section"), int) or not (0 <= data["section"] <= 5):
                data["section"] = 0
    except FileNotFoundError:
        log.info("Файла настроек нет, беру значения по умолчанию: %s", SETTINGS_PATH)
    except Exception as exc:
        log.error("Настройки не прочитаны:\n%s", debug.exception_details(exc))
    log.debug("Настройки загружены: %r", data)
    return data


def _atomic_write(path, text):
    """Записать во временный файл и подменить: при вылете старый файл цел."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def save(data):
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        _atomic_write(SETTINGS_PATH, json.dumps(data, ensure_ascii=False, indent=2))
        log.debug("Настройки сохранены: %r", data)
        return True
    except Exception as exc:
        log.error("Настройки не сохранены:\n%s", debug.exception_details(exc))
        return False


def read_token():
    try:
        with open(TOKEN_PATH, "r", encoding="utf-8") as f:
            token = f.read().strip()
        log.debug("Токен прочитан, длина %d", len(token or ""))
        return token or None
    except FileNotFoundError:
        log.info("Файла токена нет: %s", TOKEN_PATH)
        return None
    except Exception as exc:
        log.error("Токен не прочитан:\n%s", debug.exception_details(exc))
        return None


def write_token(token):
    os.makedirs(APP_DIR, exist_ok=True)
    _atomic_write(TOKEN_PATH, token.strip())


def read_refresh():
    """Данные обновления токена: refresh_token, expires_in, время выдачи."""
    try:
        with open(REFRESH_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_refresh(refresh_token, expires_in=None):
    """Сохранить refresh_token, чтобы потом не проходить вход заново."""
    if not refresh_token:
        return False
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        payload = {
            "refresh_token": refresh_token,
            "expires_in": expires_in,
            "issued_at": int(time.time()),
        }
        _atomic_write(REFRESH_PATH, json.dumps(payload, ensure_ascii=False, indent=2))
        return True
    except Exception:
        return False


def clear_token():
    log.warning("Удаляю сохранённый вход")
    for path in (TOKEN_PATH, REFRESH_PATH):
        try:
            os.remove(path)
            log.debug("Файл удалён: %s", path)
        except Exception as exc:
            log.debug("Файл %s не удалён: %s", path, exc)
