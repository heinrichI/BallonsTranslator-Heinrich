"""
PaddleOCR-VL-1.8 (0.9B) через transformers AutoModelForImageTextToText.

Отличия от ocr_paddleVL16.py:
  * модель по умолчанию — локальный чекпоинт 1.8 (MODEL_DIR), докачка с HF
    намеренно отключена (download_file_list = None);
  * chat-шаблон берётся из чекпоинта (chat_template.jinja), встроенный
    _CHAT_TEMPLATE остаётся только fallback-ом для дообученных ди ров, где
    своего шаблона нет;
  * бюджет пикселей выставляется атрибутами image_processor.min_pixels/
    max_pixels: у remote-code процессора 1.8 аргумент size= помечен "not used"
    (smart_resize читает self.min_pixels/self.max_pixels), а в transformers>=5
    плоские images_kwargs ещё и молча игнорируются — в 1.6 override для
    task=spotting фактически не применялся;
  * task=spotting: модель отдаёт координаты строк токенами <|LOC_nnn|>
    (n = 0..999, нормировка по переданному изображению). Они парсятся в
    квадры и записываются в blk.lines, после чего пересчитываются
    угол/дистанции/_bbox блока (см. _apply_textlines).

Ленивая загрузка: модель поднимается при первом OCR (см. cfg.module.load_model_on_demand).
"""

import math
import re
import warnings
from typing import Dict, List, Optional, Tuple

import numpy as np
import torch
from PIL import Image

from transformers import AutoModelForImageTextToText, AutoProcessor
from transformers.modeling_rope_utils import ROPE_INIT_FUNCTIONS

from .base import OCRBase, register_OCR, DEFAULT_DEVICE, DEVICE_SELECTOR, TextBlock
from modules.ocr.utils import is_garbage_text, get_min_pixels, image_pixel_budget
from utils.textblock import examine_textblk

# жёстко прописанный локальный чекпоинт 1.8 (параметр model_path перезаписывает)
MODEL_DIR = r"j:\Comic translate\PaddleOCR-VL-1.8"

# ---------------------------------------------------------------------------
# Разбор spotting-вывода: "<текст><|LOC_x1|><|LOC_y1|>...<|LOC_x4|><|LOC_y4|>"
# ---------------------------------------------------------------------------

LOC_RUN_RE = re.compile(r"(?:<\|LOC_\d{1,4}\|>)+")
LOC_NUM_RE = re.compile(r"<\|LOC_(\d{1,4})\|>")

# всего 1000 LOC-токенов (LOC_0..LOC_999) => координата = n / LOC_SCALE * dim
LOC_SCALE = 1000.0


def strip_loc_tokens(text: str) -> str:
    """Убрать координатные токены (остальной текст, включая \\n, сохраняется)."""
    if not text:
        return ""
    return LOC_RUN_RE.sub("", text).strip()


def _loc_points(run: str) -> List[Tuple[float, float]]:
    """'<|LOC_0|><|LOC_0|><|LOC_9|>...' -> [(0, 0), (9, ...), ...] в единицах LOC."""
    nums = [int(n) for n in LOC_NUM_RE.findall(run)]
    if len(nums) % 2:
        # висячая координата (обрезка по max_new_tokens) — отбрасываем последнюю
        nums = nums[:-1]
    pts = list(zip(nums[0::2], nums[1::2]))
    if len(pts) >= 5 and pts[4] == pts[0]:
        pts = pts[:4]           # модель иногда замыкает контур (5-я точка = 1-я)
    return pts[:4]


def normalize_quad(pts: List[Tuple[float, float]]) -> Optional[List[List[float]]]:
    """Привести квадр к конвенции TextBlock.lines: ровно 4 точки, p0->p1 —
    направление чтения (самая длинная сторона, при равных — верхняя/левая),
    для горизонтального текста p0.x <= p1.x, для вертикального p0.y <= p1.y.
    Обход p0->p1->p2->p3 при этом остаётся обходом периметра, как ждут
    get_transformed_region / examine_textblk.

    None — квадр вырожден.
    """
    if len(pts) != 4:
        return None
    pts = [(float(x), float(y)) for x, y in pts]

    # самая длинная сторона как сторона чтения; при равных длинах — верхняя
    # (для горизонтального текста) / левая (для вертикального), т.е. та, что
    # начинается выше всех
    best_i, best_len, best_tie = None, -1.0, None
    for i in range(4):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % 4]
        ln = math.hypot(x2 - x1, y2 - y1)
        if ln <= 0:
            continue
        if best_len < 0 or ln > best_len + 1e-6 or (abs(ln - best_len) <= 1e-6 and y1 < best_tie):
            best_i, best_len, best_tie = i, ln, y1
    if best_i is None or best_len <= 0:
        return None
    pts = pts[best_i:] + pts[:best_i]

    dx = pts[1][0] - pts[0][0]
    dy = pts[1][1] - pts[0][1]
    vertical = abs(dy) >= abs(dx)
    if (vertical and dy < 0) or (not vertical and dx < 0):
        # тот же обход периметра в обратную сторону, но сторона чтения та же
        pts = [pts[1], pts[0], pts[3], pts[2]]

    return [[x, y] for x, y in pts]


def parse_spotting_output(raw: str, img_w: int, img_h: int,
                          loc_scale: float = LOC_SCALE) -> List[Tuple[str, Optional[List[List[float]]]]]:
    """Разобрать spotting-ответ модели.

    Args:
        raw: сырой текст ответа (с <|LOC_nnn|>).
        img_w, img_h: размер изображения, которое подавалось модели
            (нормировка LOC относится к нему, пиксели восстанавливаются
            линейно, т.к. процессор масштабирует с сохранением пропорций).

    Returns:
        [(text, quad|None), ...] в порядке генерации; quad — 4 точки в
        пиксельных координатах этого изображения. Текст без бокса
        приклеивается к предыдущей строке (бокс один на строку).
    """
    if not raw:
        return []

    texts = LOC_RUN_RE.split(raw)
    runs = LOC_RUN_RE.findall(raw)
    out: List[Tuple[str, Optional[List[List[float]]]]] = []

    for i, text in enumerate(texts):
        t = text.strip()
        run = runs[i] if i < len(runs) else None

        quad = None
        if run:
            pts = _loc_points(run)
            if len(pts) == 4:
                scaled = [(x / loc_scale * img_w, y / loc_scale * img_h) for x, y in pts]
                scaled = [(min(max(x, 0.0), float(img_w)), min(max(y, 0.0), float(img_h)))
                          for x, y in scaled]
                quad = normalize_quad(scaled)

        if not t and quad is None:
            continue
        if quad is None and out and t:
            # осиротевший текст (модель не дала бокс) — дописываем в предыдущую строку
            prev_text, prev_quad = out[-1]
            out[-1] = (f"{prev_text}\n{t}" if prev_text else t, prev_quad)
            continue
        out.append((t, quad))

    return out


def join_lines(lines: List[Tuple[str, Optional[List[List[float]]]]]) -> str:
    """Текст spotting-разбора одной строкой ('\\n' сохраняется, как в 1.6)."""
    return "\n".join(t for t, _ in lines if t).strip()


# ---------------------------------------------------------------------------
# OCR-модуль
# ---------------------------------------------------------------------------

@register_OCR('PaddleOCRVL18')
class PaddleOCRVL18(OCRBase):
    """
    PaddleOCR-VL-1.8: распознавание текста по блоку (task=ocr) и spotting
    с координатами строк (task=spotting).

    Поддерживает пользовательские пути к дообученным чекпоинтам (model_path);
    переключение cpu/cuda без перезагрузки; bfloat16 на cuda (если поддерживается).
    Требуется transformers>=5.0.0.
    """
    params = {
        "device": DEVICE_SELECTOR(),
        "model_path": {
            "value": MODEL_DIR,
            "description": r"Path to PaddleOCR-VL-1.8 model dir (default: j:\Comic translate\PaddleOCR-VL-1.8)",
        },
        "task": {
            "type": "selector",
            "options": ["ocr", "table", "chart", "formula", "spotting", "seal"],
            "value": "ocr",
            "description": "OCR task mode: 'ocr' for text recognition, 'spotting' for detection + recognition (fills textline boxes), others for specialized parsing"
        },
        "max_new_tokens": {
            "value": 1024,
            "description": "Max generation tokens (spotting spends ~9 tokens per textline on coordinates)"
        },
        "attn_implementation": {
            "type": "selector",
            "options": ["auto", "flash_attention_2"],
            "value": "auto",
            "description": "Attention implementation: 'auto' (default) or 'flash_attention_2' for speed/memory boost"
        },
        "update_textlines": {
            "type": "selector",
            "options": ["off", "fill_only", "always"],
            "value": "always",
            "description": "task=spotting only: write parsed textline boxes into blk.lines. 'fill_only' keeps detector lines, 'off' keeps text only"
        },
        "expand_bbox": {
            "type": "checkbox",
            "value": True,
            "description": "task=spotting only: grow the block bbox to cover parsed textlines"
        },
        "keep_detected_font_size": {
            "type": "checkbox",
            "value": False,
            "description": "task=spotting only: adopt font size measured from parsed textlines instead of the detector's one (measured value always goes to detected_font_size)"
        },
        "description": "PaddleOCR-VL-1.8 OCR module (local checkpoint, spotting textline boxes).",
    }
    device = DEFAULT_DEVICE

    PROMPTS = {
        "ocr": "OCR:",
        "table": "Table Recognition:",
        "formula": "Formula Recognition:",
        "chart": "Chart Recognition:",
        "spotting": "Spotting:",
        "seal": "Seal Recognition:",
    }

    SPOTTING_UPSCALE_THRESHOLD = 1500

    MAX_PIXELS = {
        "ocr": 1280 * 28 * 28,
        "spotting": 2048 * 28 * 28,
        "table": 1280 * 28 * 28,
        "formula": 1280 * 28 * 28,
        "chart": 1280 * 28 * 28,
        "seal": 1280 * 28 * 28,
    }

    # докачка не нужна: чекпоинт лежит локально, путь задаётся параметром model_path
    download_file_list = None

    _load_model_keys = {'model', 'processor'}

    # Fallback для чекпоинтов без chat_template.jinja (сам 1.8 свой шаблон имеет)
    _CHAT_TEMPLATE = (
        "{%- if not cls_token is defined -%}"
        "    {%- set cls_token = \"<|begin_of_sentence|>\" -%}"
        "{%- endif -%}"
        "{{- cls_token -}}"
        "{%- for message in messages -%}"
        "    {%- if message[\"role\"] == \"user\" -%}"
        "        {{- \"User: \" -}}"
        "        {%- for content in message[\"content\"] -%}"
        "            {%- if content[\"type\"] == \"image\" -%}"
        "                {{ \"<|IMAGE_START|><|IMAGE_PLACEHOLDER|><|IMAGE_END|>\" }}"
        "            {%- endif -%}"
        "        {%- endfor -%}"
        "        {%- for content in message[\"content\"] -%}"
        "            {%- if content[\"type\"] == \"text\" -%}"
        "                {{ content[\"text\"] }}"
        "            {%- endif -%}"
        "        {%- endfor -%}"
        "        {{ \"\\n\" -}}"
        "    {%- elif message[\"role\"] == \"assistant\" -%}"
        "        {{- \"Assistant:\\n\" -}}"
        "        {%- for content in message[\"content\"] -%}"
        "            {%- if content[\"type\"] == \"text\" -%}"
        "                {{ content[\"text\"] }}"
        "            {%- endif -%}"
        "        {%- endfor -%}"
        "        {{ eos_token -}}"
        "    {%- endif -%}"
        "{%- endfor -%}"
        "{%- if add_generation_prompt -%}"
        "    {{- \"Assistant:\\n\" -}}"
        "{%- endif -%}"
    )

    @staticmethod
    def _ensure_default_rope():
        """Register 'default' ROPE_INIT_FUNCTIONS entry if missing (transformers >=5.x compat)."""
        if 'default' not in ROPE_INIT_FUNCTIONS:
            def _compute_default_rope_parameters(config, device=None, seq_len=None, **kw):
                head_dim = getattr(config, 'head_dim', None) or config.hidden_size // config.num_attention_heads
                dim = int(head_dim)
                base = config.rope_theta
                inv_freq = 1.0 / (base ** (torch.arange(0, dim, 2, dtype=torch.int64).to(device=device, dtype=torch.float) / dim))
                return inv_freq, 1.0
            ROPE_INIT_FUNCTIONS['default'] = _compute_default_rope_parameters

    def __init__(self, **params) -> None:
        super().__init__(**params)
        self.device = self.get_param_value('device')
        self.model = None
        self.processor = None

    def _get_model_dir(self):
        model_path = self.params.get('model_path', {}).get('value', '')
        model_path = model_path.strip() if isinstance(model_path, str) else ''
        return model_path if model_path else MODEL_DIR

    def is_garbage(self, text, min_len=18):
        return is_garbage_text(text, min_len=min_len, logger=self.logger)

    # ------------------------------------------------------------------ gen

    def _prepare_inputs(self, pil_img: Image.Image, prompt_text: str):
        """Собрать входы процессора.

        Два подводных камня transformers 5.x / remote-code процессора 1.8:
        * chat-шаблон — сначала свой чекпоинту (chat_template.jinja),
          встроенный _CHAT_TEMPLATE — только для дообученных ди ров без шаблона;
        * бюджет пикселей. Аргумент size= у PaddleOCRVLImageProcessor НЕ
          участвует в ресейзе (в image_processing_paddleocr_vl.py прямо
          помечен "not used"; smart_resize берёт self.min_pixels/self.max_pixels),
          а плоские images_kwargs в transformers>=5 ещё и игнорируются с
          варнингом. Поэтому лимиты выставляются атрибутами процессора на
          время вызова и затем возвращаются.
        """
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "image", "image": pil_img},
                    {"type": "text", "text": prompt_text},
                ],
            }
        ]
        task = self.get_param_value('task')
        max_pixels = self.MAX_PIXELS.get(task, 1280 * 28 * 28)

        img_proc = self.processor.image_processor
        min_pixels = get_min_pixels(img_proc, 112896)

        base = dict(
            add_generation_prompt=True,
            tokenize=True,
            return_dict=True,
            return_tensors="pt",
        )

        last_error = None
        with warnings.catch_warnings(), image_pixel_budget(img_proc, min_pixels, max_pixels):
            warnings.filterwarnings("ignore")
            for template in (None, self._CHAT_TEMPLATE):
                kwargs = dict(base)
                if template is not None:
                    kwargs["chat_template"] = template
                try:
                    return self.processor.apply_chat_template(messages, **kwargs)
                except (TypeError, ValueError) as e:
                    last_error = e
                    self.logger.debug(
                        f"apply_chat_template(chat_template="
                        f"{'checkpoint' if template is None else 'builtin'}) failed: {e}")

        raise RuntimeError(f"apply_chat_template failed for all templates: {last_error}")

    def _generate(self, pil_img: Image.Image, prompt_text: str) -> str:
        inputs = self._prepare_inputs(pil_img, prompt_text)
        inputs = {k: v.to(self.model.device) if isinstance(v, torch.Tensor) else v
                  for k, v in inputs.items()}

        with torch.inference_mode():
            generated = self.model.generate(
                **inputs,
                max_new_tokens=self.get_param_value("max_new_tokens"),
                do_sample=False,
            )

        new_tokens = generated[:, inputs["input_ids"].shape[-1]:]
        return self.processor.batch_decode(new_tokens, skip_special_tokens=True)[0].strip()

    def _to_model_image(self, img: np.ndarray) -> Tuple[Image.Image, float]:
        """np.ndarray (RGB/RGBA) -> (PIL RGB, scale).

        scale = model_img / src_img: spotting дотягивает мелкие кропы ×2
        (кворка модели нормирована по картинке модели, поэтому квадры надо
        возвращать обратно в пиксели кропа).
        """
        pil_img = Image.fromarray(img).convert("RGB")
        task = self.get_param_value('task')
        orig_w, orig_h = pil_img.size
        scale = 1.0
        if task == "spotting" and orig_w < self.SPOTTING_UPSCALE_THRESHOLD \
                and orig_h < self.SPOTTING_UPSCALE_THRESHOLD:
            try:
                resample_filter = Image.Resampling.LANCZOS
            except AttributeError:
                resample_filter = Image.LANCZOS
            scale = 2.0
            pil_img = pil_img.resize((int(orig_w * scale), int(orig_h * scale)), resample_filter)
        return pil_img, scale

    def ocr_img(self, img: np.ndarray, want_lines: bool = False):
        """Распознать изображение.

        Args:
            img: RGB(H,W,3|4) кроп блока.
            want_lines: только для task=spotting — вернуть и разбор строк
            ([(text, quad|None)], координаты в пикселях переданного кропа).

        Returns:
            str либо (str, [(text, quad|None)]) при want_lines=True.
        """
        self._load_model()

        task = self.get_param_value('task')
        prompt_text = self.PROMPTS.get(task, "OCR:")
        pil_img, scale = self._to_model_image(img)

        raw = self._generate(pil_img, prompt_text)
        w, h = pil_img.size

        if want_lines and task == "spotting":
            lines = parse_spotting_output(raw, w, h)
            answer = join_lines(lines) or strip_loc_tokens(raw)
            if self.is_garbage(answer):
                raise Exception(f"Garbage OCR output: {answer}")
            # квадры — в пикселях изображения модели; отдаём в пикселях кропа
            scaled = []
            for text, quad in lines:
                if quad is None:
                    scaled.append((text, None))
                else:
                    scaled.append((text, [[px / scale, py / scale] for px, py in quad]))
            return answer, scaled

        answer = strip_loc_tokens(raw)
        if self.is_garbage(answer):
            raise Exception(f"Garbage OCR output: {answer}")
        return answer

    # ------------------------------------------------------- lines -> block

    def _apply_textlines(self, blk: TextBlock, parsed: List[Tuple[str, Optional[List[List[float]]]]],
                         crop_rect: Tuple[int, int, int, int],
                         page_size: Tuple[int, int]) -> bool:
        """Записать разобранные spotting-строки в blk.lines (координаты страницы)
        и пересчитать производные блока (угол, дистанции, bbox).

        Args:
            parsed: [(text, quad|None), ...] из parse_spotting_output, квадры
                в пикселях кропа crop_rect.

        Текст блока переставляется за строками: examine_textblk сортирует
        blk.lines по дистанции чтения, и n-я строка текста обязана остаться
        на месте со своим боксом.

        Returns False (блок не тронут), если режим выключен, боксов нет или
        пересчёт метрик строк упал.
        """
        mode = self.get_param_value('update_textlines')
        if mode == 'off' or not parsed:
            return False
        if mode == 'fill_only' and len(blk.lines) > 0:
            return False

        im_w, im_h = page_size
        ox, oy = crop_rect[0], crop_rect[1]

        lines = []
        texts = []
        for text, quad in parsed:
            if quad is None:
                continue
            pts = []
            for px, py in quad:
                x = int(round(min(max(px + ox, 0), im_w - 1)))
                y = int(round(min(max(py + oy, 0), im_h - 1)))
                pts.append([x, y])
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            if max(xs) - min(xs) < 2 or max(ys) - min(ys) < 2:
                continue            # вырожденный бокс — на нём ломаются строчные операции
            lines.append(pts)
            texts.append(text)

        if not lines:
            return False

        old_font_size = blk.font_size
        old_lines = blk.lines
        blk.lines = lines
        try:
            # считает angle/distance/vec/norm (и свой font_size), переводит lines в int32
            # и сортирует lines по дистанции чтения
            examine_textblk(blk, im_w, im_h, sort=True)
        except Exception as e:
            self.logger.warning(f"failed to recompute textline metrics: {e}")
            blk.lines = old_lines
            return False

        # строки текста едут за своими боксами
        if any(texts) and len(texts) == len(lines):
            key2text = {}
            for quad, text in zip(lines, texts):
                key2text.setdefault(tuple(p for pt in quad for p in pt), text)
            ordered = [key2text.get(tuple(p for pt in quad for p in pt), '')
                       for quad in blk.lines]
            if any(ordered):
                blk.text = "\n".join(t for t in ordered if t)

        # измеренный размер уходит в detected_font_size, боевой — как у детектора,
        # если не запрошено иное
        measured = blk.font_size
        if measured and measured > 0:
            blk._detected_font_size = measured
        if not self.get_param_value('keep_detected_font_size'):
            blk.font_size = old_font_size

        if self.get_param_value('expand_bbox'):
            try:
                blk.adjust_bbox(with_bbox=True, x_range=[0, im_w], y_range=[0, im_h])
            except Exception as e:
                self.logger.warning(f"failed to expand block bbox: {e}")

        return True

    # ---------------------------------------------------------------- load

    def _load_model(self):
        if self.model is not None and self.processor is not None:
            return

        self._ensure_default_rope()

        model_dir = self._get_model_dir()
        use_cuda = self.device == "cuda" and torch.cuda.is_available()
        if use_cuda:
            dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float32
        else:
            dtype = torch.float32

        attn_impl = self.get_param_value('attn_implementation')
        load_kwargs = {'trust_remote_code': True}
        if attn_impl == "flash_attention_2":
            load_kwargs["attn_implementation"] = "flash_attention_2"

        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Unrecognized keys in .rope_parameters.")
            warnings.filterwarnings("ignore", message="`torch_dtype` is deprecated")
            warnings.filterwarnings("ignore", message="`PaddleOCRVLProcessor` defines")
            model = AutoModelForImageTextToText.from_pretrained(
                model_dir,
                dtype=dtype,
                **load_kwargs
            ).to(self.device).eval()

        processor = AutoProcessor.from_pretrained(model_dir, trust_remote_code=True)

        try:
            if getattr(model, "generation_config", None) is not None:
                if model.generation_config.pad_token_id is None:
                    model.generation_config.pad_token_id = processor.tokenizer.eos_token_id
        except Exception:
            pass

        self.model = model
        self.processor = processor

        self.module_init_report = {
            'module': self.name or 'PaddleOCRVL18',
            'device': self.device,
            'model_dir': model_dir,
            'success': True,
        }

    # ------------------------------------------------------------- blk list

    def _ocr_blk_list(self, img: np.ndarray, blk_list: List[TextBlock], *args, **kwargs):
        im_h, im_w = img.shape[:2]
        task = self.get_param_value('task')
        want_lines = task == 'spotting' and self.get_param_value('update_textlines') != 'off'

        for blk in blk_list:
            x1, y1, x2, y2 = blk.absBounding_rect()
            x1 = int(max(0, x1 - 10))
            x2 = int(min(im_w, x2 + 10))
            y1 = int(max(0, y1 - 2))
            y2 = int(min(im_h, y2 + 5))
            if x1 >= x2 or y1 >= y2:
                self.logger.warning('invalid textbbox to target img')
                blk.text = ['']
                continue
            region = img[y1:y2, x1:x2]
            try:
                if want_lines:
                    answer, parsed = self.ocr_img(region, want_lines=True)
                    if self._apply_textlines(blk, parsed, (x1, y1, x2, y2), (im_w, im_h)):
                        n_lines = len(blk.lines)
                        n_texts = 1 + blk.get_text().count('\n')
                        if n_texts != n_lines:
                            self.logger.debug(
                                f"spotting: {n_lines} boxes vs {n_texts} text lines in block")
                else:
                    answer = self.ocr_img(region)
                # если строки в блок не записывались (или их нет) — текст как есть
                if not blk.get_text():
                    blk.text = answer
            except Exception as e:
                self.logger.error(f"_ocr_blk_list: {e}", exc_info=self.debug_mode)
                blk.text = ['']

    # ---------------------------------------------------------------- param

    def _unload_model(self):
        if self.model is not None:
            try:
                del self.model
            except Exception:
                pass
        self.model = None
        self.processor = None
        try:
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    def updateParam(self, param_key: str, param_content):
        super().updateParam(param_key, param_content)
        if param_key == 'model_path':
            # при смене пути модель перезагружается сразу, чтобы не держать
            # в памяти старый чекпоинт
            self._unload_model()
            try:
                self._load_model()
                self.logger.info(f"Reloaded OCR model from {self._get_model_dir()}")
            except Exception as e:
                self.logger.error(f"Failed to load model from new model_path: {e}", exc_info=self.debug_mode)
                self._unload_model()
                self.module_init_report = {
                    'module': self.name or 'PaddleOCRVL18',
                    'device': self.device,
                    'model_dir': self._get_model_dir(),
                    'success': False,
                    'error': str(e),
                }
            return

        device = self.get_param_value('device')
        if self.device != device:
            if self.model is not None:
                try:
                    self.model.to(device)
                except Exception as e:
                    self.logger.error(f"Failed to move model to device {device}: {e}")
            self.device = device


if __name__ == "__main__":
    import sys as _sys
    import os as _os
    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))

    import numpy as _np
    import torch as _torch
    from PIL import Image as _Image

    TEST_IMAGE = r"j:\Comic translate\OCR_bench\test_data\en\Archie & Friends - Summer Vacation 001-003_0.png"
    EXPECTED = "HEY, KIDS! I FIGURED, IF I CAN'T BRING THE BEACH CROWD TO ME, I'LL COME TO YOU!"

    _device = "cuda" if _torch.cuda.is_available() else "cpu"
    print(f"Using device: {_device}")

    _img = _np.array(_Image.open(TEST_IMAGE).convert("RGB"))

    _ocr = PaddleOCRVL18(device=_device)
    _result = _ocr.ocr_img(_img)
    print("OCR OUTPUT:", repr(_result))
    print("CONTAINS EXPECTED:", EXPECTED.upper() in " ".join(_result.upper().split()))

    _sp = PaddleOCRVL18(device=_device, task="spotting")
    _txt, _parsed = _sp.ocr_img(_img, want_lines=True)
    print("SPOTTING OUTPUT:", repr(_txt))
    for _t, _q in _parsed:
        print("   ", _t, "->", _q)
