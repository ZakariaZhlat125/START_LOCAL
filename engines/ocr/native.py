"""The installed Tesseract library, called in-process inside OCR pool workers.

Starting tesseract.exe costs more than reading a number crop does: every call
loads the language models again. This keeps them loaded. It is the same engine
and models with the same options, so the readings are the same.

Only disposable pool workers enable it. A native crash or a hang there ends one
worker, and the supervisor carries on with tesseract.exe; the web server and the
job's own process never load the library.
"""
from __future__ import annotations

import atexit
import ctypes
import faulthandler
import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_COLUMNS = ("level", "page_num", "block_num", "par_num", "line_num", "word_num",
            "left", "top", "width", "height", "conf", "text")
_enabled = False
_library = None
_engines: dict[str, int] = {}


class NativeOCRError(RuntimeError):
    """The library could not read this image; the caller may use tesseract.exe."""


def _load(command: str):
    folder = Path(command).resolve().parent
    path = folder / "libtesseract-5.dll"
    if os.name != "nt" or not path.is_file() or not (folder / "tessdata").is_dir():
        return None
    os.add_dll_directory(str(folder))
    library = ctypes.CDLL(str(path))
    pointer, text, number = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int
    for name, result, arguments in (
        ("TessBaseAPICreate", pointer, ()),
        ("TessBaseAPIInit2", number, (pointer, text, text, number)),
        ("TessBaseAPIEnd", None, (pointer,)),
        ("TessBaseAPIDelete", None, (pointer,)),
        ("TessBaseAPIClear", None, (pointer,)),
        ("TessBaseAPISetVariable", number, (pointer, text, text)),
        ("TessBaseAPISetPageSegMode", None, (pointer, number)),
        ("TessBaseAPISetImage", None, (pointer, text, number, number, number, number)),
        ("TessBaseAPIRecognize", number, (pointer, pointer)),
        ("TessBaseAPIGetTsvText", pointer, (pointer, number)),
        ("TessDeleteText", None, (pointer,)),
        ("TessMonitorCreate", pointer, ()),
        ("TessMonitorDelete", None, (pointer,)),
        ("TessMonitorSetDeadlineMSecs", None, (pointer, number)),
    ):
        function = getattr(library, name)
        function.restype, function.argtypes = result, arguments
    library.tessdata = os.fsencode(str(folder / "tessdata"))
    return library


def enable(command: str) -> bool:
    """Turn the library on for this worker process, if it is installed."""
    global _enabled, _library
    if _library is None and command:
        try:
            _library = _load(command)
        except (OSError, AttributeError):
            logger.warning("Tesseract library unavailable; using the executable", exc_info=True)
    _enabled = _library is not None
    return _enabled


def disable() -> None:
    global _enabled
    _enabled = False


def is_enabled() -> bool:
    return _enabled


def _close_engines() -> None:
    while _engines:
        _, handle = _engines.popitem()
        _library.TessBaseAPIEnd(handle)
        _library.TessBaseAPIDelete(handle)


def _engine(languages: str) -> int:
    handle = _engines.get(languages)
    if handle is None:
        handle = _library.TessBaseAPICreate()
        # 1 is the LSTM engine, as in "--oem 1".
        if _library.TessBaseAPIInit2(handle, _library.tessdata, languages.encode(), 1) != 0:
            _library.TessBaseAPIDelete(handle)
            raise NativeOCRError(f"Could not load Tesseract languages {languages}")
        _library.TessBaseAPISetVariable(handle, b"debug_file", os.devnull.encode())
        if not _engines:
            atexit.register(_close_engines)
        _engines[languages] = handle
    return handle


def _parse(tsv: str) -> dict[str, list]:
    data: dict[str, list] = {name: [] for name in _COLUMNS}
    for line in tsv.split("\n"):
        cells = line.split("\t")
        if len(cells) < 11 or cells[0] == "level":
            continue
        cells += [""] * (12 - len(cells))
        for name, cell in zip(_COLUMNS, cells):
            if name == "conf":
                data[name].append(int(float(cell)))  # as pytesseract reports it
            else:
                data[name].append(cell if name == "text" else int(cell))
    return data


def image_to_data(image, languages: str, psm: int, *, digits_only: bool = False,
                  timeout: float = 35) -> dict[str, list]:
    """Equivalent of pytesseract.image_to_data for an 8-bit grayscale image."""
    if not _enabled:
        raise NativeOCRError("Tesseract library is not enabled in this process")
    if image.mode != "L":
        raise NativeOCRError(f"Unsupported image mode {image.mode}")
    handle = _engine(languages)
    _library.TessBaseAPISetPageSegMode(handle, psm)
    _library.TessBaseAPISetVariable(handle, b"preserve_interword_spaces", b"1")
    _library.TessBaseAPISetVariable(
        handle, b"tessedit_char_whitelist", b"0123456789" if digits_only else b"")
    monitor = _library.TessMonitorCreate()
    # The deadline is only checked between words. If recognition never gets
    # that far, end this worker so that a stuck page cannot block the job.
    watchdog = sys.__stderr__ is not None
    if watchdog:
        faulthandler.dump_traceback_later(timeout * 2, exit=True, file=sys.__stderr__)
    try:
        _library.TessMonitorSetDeadlineMSecs(monitor, int(timeout * 1000))
        pixels = image.tobytes()
        _library.TessBaseAPISetImage(handle, pixels, image.width, image.height, 1, image.width)
        if _library.TessBaseAPIRecognize(handle, monitor) != 0:
            raise RuntimeError("Tesseract process timeout")
        output = _library.TessBaseAPIGetTsvText(handle, 0)
        if not output:
            raise NativeOCRError("Tesseract returned no result")
        try:
            return _parse(ctypes.string_at(output).decode("utf-8", "replace"))
        finally:
            _library.TessDeleteText(output)
    finally:
        if watchdog:
            faulthandler.cancel_dump_traceback_later()
        _library.TessBaseAPIClear(handle)
        _library.TessMonitorDelete(monitor)
