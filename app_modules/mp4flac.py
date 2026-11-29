# -*- coding: utf-8 -*-
"""Перекладка FLAC из контейнера MP4 в обычный файл .flac.

Яндекс отдаёт lossless как FLAC внутри MP4. Звук не пересжимается: из MP4
берутся служебные блоки FLAC (параметры потока) и сами кадры FLAC, и они
пишутся подряд в файл .flac. Результат совпадает со звуком исходника бит в бит.
"""
import struct

from . import debug

log = debug.get_logger("mp4flac")

_CONTAINERS = (b"moov", b"trak", b"mdia", b"minf", b"stbl")
_COPY_BLOCK = 1024 * 1024


class Mp4FlacError(Exception):
    """Файл не похож на FLAC в MP4 или устроен так, что перекладка невозможна."""


def _boxes(data, start, end):
    """Боксы внутри куска данных: (тип, начало содержимого, конец бокса)."""
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack(">I4s", data[pos:pos + 8])
        header = 8
        if size == 1:
            if pos + 16 > end:
                raise Mp4FlacError("Обрезан заголовок бокса")
            size = struct.unpack(">Q", data[pos + 8:pos + 16])[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            raise Mp4FlacError("Битая структура MP4 у бокса %r" % kind)
        yield kind, pos + header, pos + size
        pos += size


def _read_moov(f):
    """Найти в файле moov, читая только заголовки верхних боксов."""
    f.seek(0, 2)
    file_size = f.tell()
    pos = 0
    moov = None
    while pos + 8 <= file_size:
        f.seek(pos)
        head = f.read(16)
        size, kind = struct.unpack(">I4s", head[:8])
        header = 8
        if size == 1:
            size = struct.unpack(">Q", head[8:16])[0]
            header = 16
        elif size == 0:
            size = file_size - pos
        if size < header or pos + size > file_size:
            raise Mp4FlacError("Битая структура MP4 у бокса %r" % kind)
        if kind == b"moof":
            raise Mp4FlacError("Фрагментированный MP4 не поддерживается")
        if kind == b"moov":
            f.seek(pos + header)
            moov = f.read(size - header)
        pos += size
    if moov is None:
        raise Mp4FlacError("В файле нет описания дорожек (moov)")
    return moov


def _find(data, start, end, path):
    """Пройти вглубь по цепочке типов боксов, вернуть все совпадения."""
    found = []
    for kind, body, box_end in _boxes(data, start, end):
        if kind != path[0]:
            continue
        if len(path) == 1:
            found.append((body, box_end))
        else:
            found.extend(_find(data, body, box_end, path[1:]))
    return found


def _flac_track(moov):
    """Содержимое stbl дорожки с FLAC и блоки метаданных FLAC из dfLa."""
    for stbl, stbl_end in _find(moov, 0, len(moov), (b"trak", b"mdia", b"minf", b"stbl")):
        tables = {}
        for kind, body, box_end in _boxes(moov, stbl, stbl_end):
            tables[kind] = (body, box_end)
        if b"stsd" not in tables:
            continue
        body, box_end = tables[b"stsd"]
        # версия и флаги, число записей, затем записи образцов
        entry = body + 8
        if entry + 8 > box_end:
            continue
        size, kind = struct.unpack(">I4s", moov[entry:entry + 8])
        if kind != b"fLaC":
            continue
        # Аудиозапись: 8 байт заголовка и 28 байт полей, дальше вложенные боксы.
        for sub, sub_body, sub_end in _boxes(moov, entry + 36, entry + size):
            if sub == b"dfLa":
                return tables, moov[sub_body + 4:sub_end]
        raise Mp4FlacError("У дорожки FLAC нет блока параметров dfLa")
    raise Mp4FlacError("В файле нет дорожки FLAC")


def is_flac_mp4(path):
    """Лежит ли в файле FLAC внутри MP4."""
    try:
        with open(path, "rb") as f:
            _flac_track(_read_moov(f))
        return True
    except Mp4FlacError:
        return False
    except Exception as exc:
        log.debug("Проверка FLAC в MP4 не удалась: %s", exc)
        return False


def _metadata_blocks(raw):
    """Блоки метаданных FLAC с правильным флагом последнего блока."""
    blocks = []
    pos = 0
    while pos + 4 <= len(raw):
        head = raw[pos]
        length = struct.unpack(">I", b"\x00" + raw[pos + 1:pos + 4])[0]
        if pos + 4 + length > len(raw):
            raise Mp4FlacError("Обрезан блок метаданных FLAC")
        blocks.append((head & 0x7F, raw[pos + 4:pos + 4 + length]))
        pos += 4 + length
        if head & 0x80:
            break
    if not blocks or blocks[0][0] != 0 or len(blocks[0][1]) != 34:
        raise Mp4FlacError("Нет параметров потока FLAC (STREAMINFO)")
    out = bytearray()
    for number, (kind, payload) in enumerate(blocks):
        last = 0x80 if number == len(blocks) - 1 else 0
        out.append(last | kind)
        out += struct.pack(">I", len(payload))[1:]
        out += payload
    return bytes(out)


def _samples(moov, tables):
    """Смещения и размеры кадров по таблицам stsz, stsc и stco/co64."""
    if b"stsz" not in tables or b"stsc" not in tables:
        raise Mp4FlacError("Нет таблиц образцов")
    body, _end = tables[b"stsz"]
    uniform, count = struct.unpack(">II", moov[body + 4:body + 12])
    if uniform:
        sizes = [uniform] * count
    else:
        sizes = list(struct.unpack(">%dI" % count, moov[body + 12:body + 12 + 4 * count]))

    body, _end = tables[b"stsc"]
    entries = struct.unpack(">I", moov[body + 4:body + 8])[0]
    runs = [
        struct.unpack(">III", moov[body + 8 + 12 * i:body + 20 + 12 * i])[:2]
        for i in range(entries)
    ]

    if b"stco" in tables:
        body, _end = tables[b"stco"]
        chunks = struct.unpack(">I", moov[body + 4:body + 8])[0]
        offsets = struct.unpack(">%dI" % chunks, moov[body + 8:body + 8 + 4 * chunks])
    elif b"co64" in tables:
        body, _end = tables[b"co64"]
        chunks = struct.unpack(">I", moov[body + 4:body + 8])[0]
        offsets = struct.unpack(">%dQ" % chunks, moov[body + 8:body + 8 + 8 * chunks])
    else:
        raise Mp4FlacError("Нет таблицы смещений кусков")
    if not runs:
        raise Mp4FlacError("Пустая таблица кусков")

    result = []
    sample = 0
    run = 0
    for chunk_number, offset in enumerate(offsets, 1):
        while run + 1 < len(runs) and runs[run + 1][0] <= chunk_number:
            run += 1
        for _ in range(runs[run][1]):
            if sample >= count:
                break
            result.append((offset, sizes[sample]))
            offset += sizes[sample]
            sample += 1
    if sample != count:
        raise Mp4FlacError("Таблицы образцов не сходятся: %d из %d" % (sample, count))
    return result


def remux(source, target):
    """Переложить FLAC из MP4 в .flac. Возвращает число кадров."""
    with open(source, "rb") as src:
        moov = _read_moov(src)
        tables, raw_blocks = _flac_track(moov)
        header = b"fLaC" + _metadata_blocks(raw_blocks)
        samples = _samples(moov, tables)
        if not samples:
            raise Mp4FlacError("В дорожке нет кадров")
        src.seek(0, 2)
        file_size = src.tell()
        # Склеиваю соседние кадры в сплошные куски, чтобы копировать крупно.
        spans = []
        for offset, size in samples:
            if offset + size > file_size:
                raise Mp4FlacError("Кадр выходит за конец файла")
            if spans and spans[-1][0] + spans[-1][1] == offset:
                spans[-1][1] += size
            else:
                spans.append([offset, size])
        src.seek(samples[0][0])
        sync = src.read(2)
        if len(sync) < 2 or sync[0] != 0xFF or (sync[1] & 0xFE) != 0xF8:
            raise Mp4FlacError("Первый кадр не похож на кадр FLAC")
        with open(target, "wb") as out:
            out.write(header)
            for offset, size in spans:
                src.seek(offset)
                left = size
                while left:
                    piece = src.read(min(left, _COPY_BLOCK))
                    if not piece:
                        raise Mp4FlacError("Файл оборвался при копировании")
                    out.write(piece)
                    left -= len(piece)
    log.debug("FLAC переложен из MP4: %d кадров, %d кусков", len(samples), len(spans))
    return len(samples)
