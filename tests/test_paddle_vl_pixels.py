"""Тесты бюджета пикселей PaddleOCR-VL (modules/ocr/utils/paddle_vl_pixels.py).

Чистые функции, без torch/transformers: проверяется именно механизм
(атрибуты процессора + возврат после вызова), а не конкретная версия библиотеки.
"""

import pytest

from modules.ocr.utils import get_min_pixels, image_pixel_budget


class SizeDictish(dict):
    pass


class FakeProc:
    def __init__(self, min_pixels=112896, max_pixels=1003520, with_size=True):
        if min_pixels is not None:
            self.min_pixels = min_pixels
        if max_pixels is not None:
            self.max_pixels = max_pixels
        if with_size:
            self.size = SizeDictish(shortest_edge=min_pixels or 112896,
                                    longest_edge=max_pixels or 1003520)


# ------------------------------------------------------------- get_min_pixels

def test_get_min_pixels_from_attr():
    assert get_min_pixels(FakeProc(min_pixels=200000)) == 200000


def test_get_min_pixels_from_size_mapping():
    proc = FakeProc(with_size=True)
    del proc.min_pixels
    assert get_min_pixels(proc) == 112896


def test_get_min_pixels_default_when_nothing_known():
    class Bare:
        pass
    assert get_min_pixels(Bare(), 12345) == 12345


def test_get_min_pixels_ignores_garbage():
    proc = FakeProc()
    proc.min_pixels = None
    proc.size = SizeDictish(shortest_edge=0)
    assert get_min_pixels(proc, 999) == 999


# ------------------------------------------------------- image_pixel_budget

def test_budget_sets_and_restores():
    proc = FakeProc(min_pixels=112896, max_pixels=1003520)
    with image_pixel_budget(proc, 112896, 1605632):
        assert proc.max_pixels == 1605632
        assert proc.size["longest_edge"] == 1605632
    assert proc.max_pixels == 1003520
    assert proc.size["longest_edge"] == 1003520
    assert proc.min_pixels == 112896


def test_budget_restores_on_exception():
    proc = FakeProc()
    with pytest.raises(RuntimeError):
        with image_pixel_budget(proc, 112896, 1605632):
            assert proc.max_pixels == 1605632
            raise RuntimeError("boom")
    assert proc.max_pixels == 1003520
    assert proc.size["longest_edge"] == 1003520


def test_budget_nested_is_per_call():
    """Вложенные вызовы (например spotting внутри общего прогона) не должны
    съедать внешний лимит."""
    proc = FakeProc()
    with image_pixel_budget(proc, 112896, 1003520):
        with image_pixel_budget(proc, 112896, 1605632):
            assert proc.max_pixels == 1605632
        assert proc.max_pixels == 1003520
    assert proc.max_pixels == 1003520


def test_budget_on_processor_without_attrs_is_noop():
    class Bare:
        pass
    proc = Bare()
    with image_pixel_budget(proc, 112896, 1605632):
        pass
    assert not hasattr(proc, "min_pixels")
    assert not hasattr(proc, "max_pixels")


def test_budget_keeps_size_when_missing_keys():
    proc = FakeProc()
    proc.size = SizeDictish(max_pixels=1003520)     # нет shortest_edge/longest_edge
    with image_pixel_budget(proc, 112896, 1605632):
        assert proc.max_pixels == 1605632
        assert "longest_edge" not in proc.size
    assert proc.size == SizeDictish(max_pixels=1003520)


def test_budget_max_only_keeps_min():
    proc = FakeProc(min_pixels=112896)
    with image_pixel_budget(proc, None, 1605632):
        assert proc.min_pixels == 112896
        assert proc.max_pixels == 1605632
    assert proc.max_pixels == 1003520
