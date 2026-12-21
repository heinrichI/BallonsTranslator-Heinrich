"""Бюджет пикселей для PaddleOCR-VL процессоров.

Зачем нужен отдельный хелпер: у remote-code PaddleOCRVLImageProcessor
(modeling/image_processing_paddleocr_vl.py) аргумент ``size=`` в preprocess
объявлен, но в ресейзе НЕ участвует — self.size помечен ``# not used``, а
smart_resize читает self.min_pixels / self.max_pixels. Дополнительно в
transformers>=5 плоские ``images_kwargs=`` у apply_chat_template игнорируются
с варнингом "Kwargs passed to processor.__call__ have to be in processor_kwargs
dict". То есть попытка поднять бюджет пикселей аргументом молча не работает:
для task=spotting (2048*28*28 вместо дефолтных 1280*28*28) модель резала
страницы на дефолтном лимите.

Хелпер выставляет лимиты атрибутами на время вызова и возвращает их обратно,
поэтому процессор остаётся верен своему preprocessor_config.json.
"""

import contextlib
from typing import Optional


def get_min_pixels(image_processor, default: int = 112896) -> int:
    """Нижний лимит пикселей из конфига процессора (min_pixels / shortest_edge)."""
    for attr in ("min_pixels", "min_tokens"):
        value = getattr(image_processor, attr, None)
        if isinstance(value, int) and value > 0:
            return value
    size = getattr(image_processor, "size", None)
    if size is not None:
        for key in ("shortest_edge", "min_pixels"):
            try:
                value = size.get(key) if hasattr(size, "get") else getattr(size, key, None)
            except Exception:
                value = None
            if isinstance(value, int) and value > 0:
                return value
    return default


@contextlib.contextmanager
def image_pixel_budget(image_processor, min_pixels: Optional[int] = None,
                       max_pixels: Optional[int] = None):
    """Временно ограничить число пикселей, до которого процессор доскейлит картинку.

    Ничего не делает (и не падает), если у процессора нет соответствующих
    атрибутов — тогда остаётся только переданный size=/images_kwargs= путь,
    который могут понимать другие версии transformers.
    """
    saved_min = getattr(image_processor, "min_pixels", None)
    saved_max = getattr(image_processor, "max_pixels", None)
    size = getattr(image_processor, "size", None)
    saved_size = None
    try:
        if min_pixels is not None and saved_min is not None:
            image_processor.min_pixels = min_pixels
        if max_pixels is not None and saved_max is not None:
            image_processor.max_pixels = max_pixels
        # на случай версии, где size= всё-таки читается
        if size is not None and hasattr(size, "__setitem__") and hasattr(size, "get"):
            saved_size = (size.get("shortest_edge"), size.get("longest_edge"))
            if min_pixels is not None and size.get("shortest_edge") is not None:
                size["shortest_edge"] = min_pixels
            if max_pixels is not None and size.get("longest_edge") is not None:
                size["longest_edge"] = max_pixels
        yield
    finally:
        if saved_min is not None:
            image_processor.min_pixels = saved_min
        if saved_max is not None:
            image_processor.max_pixels = saved_max
        if saved_size is not None and size is not None and hasattr(size, "__setitem__"):
            if saved_size[0] is not None:
                size["shortest_edge"] = saved_size[0]
            if saved_size[1] is not None:
                size["longest_edge"] = saved_size[1]
