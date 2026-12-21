"""
PaddleOCR-VL-1.8 + MIT48pxCTC (цвета текста).

Как ocr_paddleVL16Color.py: сначала MIT48pxCTC снимает цвета по строкам
блока, затем PaddleOCR-VL-1.8 распознаёт текст. Всё остальное (spotting,
парсинг <|LOC_nnn|> в blk.lines, параметры) наследуется из ocr_paddleVL18.

ПОРЯДОК ВАЖЕН: цвета снимаются по линиям ДО обновления blk.lines из
spotting-координат (совпадает с PaddleOCRVL16Color).
"""

import copy
from typing import List

import torch

from .base import register_OCR, TextBlock
from .ocr_paddleVL18 import PaddleOCRVL18, MODEL_DIR
from modules.ocr.mit48px_ctc import OCR48pxCTC
from utils.textblock import collect_textblock_regions


@register_OCR('PaddleOCRVL18Color')
class PaddleOCRVL18Color(PaddleOCRVL18):
    """
    PaddleOCR-VL-1.8 с определением цветов через MIT48pxCTC.

    Поддерживает пользовательские пути к чекпоинтам (model_path), spotting
    с координатами строк, переключение cpu/cuda. Требуется transformers>=5.0.0.
    """
    # независимый копии params: классы не должны делить один вложенный dict
    params = copy.deepcopy(PaddleOCRVL18.params)
    params["description"] = "PaddleOCR-VL-1.8 with color detection via MIT48pxCTC."

    _load_model_keys = {'model', 'processor', 'mit_model'}

    def __init__(self, **params) -> None:
        super().__init__(**params)
        self.mit_model = None

    def _load_model(self):
        super()._load_model()
        if self.mit_model is None:
            self.mit_model = OCR48pxCTC(r'data/models/mit48pxctc_ocr.ckpt', self.device)
        self.module_init_report = {
            'module': self.name or 'PaddleOCRVL18Color',
            'device': self.device,
            'model_dir': self._get_model_dir(),
            'success': True,
        }

    def _ocr_blk_list(self, img, blk_list: List[TextBlock], *args, **kwargs):
        self._load_model()

        # цвета по строкам (линии детектора), затем распознавание 1.8
        regions, textblk_lst_indices = collect_textblock_regions(
            img, blk_list, self.mit_model.text_height, self.mit_model.maxwidth, False, None
        )
        self.mit_model(blk_list, regions, textblk_lst_indices, chunk_size=16)

        super()._ocr_blk_list(img, blk_list, *args, **kwargs)

    def _unload_model(self):
        if self.mit_model is not None:
            try:
                del self.mit_model
            except Exception:
                pass
        self.mit_model = None
        super()._unload_model()

    def updateParam(self, param_key: str, param_content):
        # super() = PaddleOCRVL18: перезагружает VL-часть по model_path и
        # переносит модель по device
        if param_key == 'model_path':
            # mit_model пересоздаётся лениво при следующем _load_model()
            self._unload_model()
        super().updateParam(param_key, param_content)

        device = self.get_param_value('device')
        if param_key == 'device' and self.mit_model is not None and self.mit_model.device != device:
            try:
                self.mit_model.to(device)
            except Exception as e:
                self.logger.error(f"Failed to move MIT48pxCTC to {device}: {e}")
                # будет пересоздан на новом устройстве при следующей загрузке
                self.mit_model = None


if __name__ == "__main__":
    import os as _os
    import sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))

    import numpy as _np
    import torch as _torch
    from PIL import Image as _Image

    TEST_IMAGE = r"j:\Comic translate\OCR_bench\test_data\en\Archie & Friends - Summer Vacation 001-003_0.png"
    EXPECTED = "HEY, KIDS! I FIGURED, IF I CAN'T BRING THE BEACH CROWD TO ME, I'LL COME TO YOU!"

    _device = "cuda" if _torch.cuda.is_available() else "cpu"
    print(f"Using device: {_device}")

    _img = _np.array(_Image.open(TEST_IMAGE).convert("RGB"))
    _ocr = PaddleOCRVL18Color(device=_device)
    _result = _ocr.ocr_img(_img)
    print("OUTPUT:", repr(_result))
    print("CONTAINS EXPECTED:", EXPECTED.upper() in " ".join(_result.upper().split()))
