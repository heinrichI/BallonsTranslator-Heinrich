"""
Тесты PaddleOCR-VL-1.8 (modules/ocr/ocr_paddleVL18.py).

Только чистые функции и контракт blk.lines: веса (1.9 ГБ) в тестах не грузятся,
сеть не трогается. Реальный прогон модели — `python modules/ocr/ocr_paddleVL18.py`.
"""

import copy

import pytest

np = pytest.importorskip("numpy")

vl18 = pytest.importorskip(
    "modules.ocr.ocr_paddleVL18",
    reason="transformers/torch not available in test env",
)

PaddleOCRVL18 = vl18.PaddleOCRVL18
MODEL_DIR = vl18.MODEL_DIR
parse_spotting_output = vl18.parse_spotting_output
strip_loc_tokens = vl18.strip_loc_tokens
normalize_quad = vl18.normalize_quad
join_lines = vl18.join_lines

from utils.textblock import TextBlock

# реальный ответ модели на OCR_bench/test_data/en/
# Archie & Friends - Summer Vacation 001-003_0.png (кроп 564x146), task=spotting
SPOTTING_RAW = (
    "HEY, KIDS! I FIGURED, IF<|LOC_0|><|LOC_0|><|LOC_987|><|LOC_0|>"
    "<|LOC_987|><|LOC_263|><|LOC_0|><|LOC_263|>\n"
    "I CAN'T BRING THE BEACH<|LOC_0|><|LOC_263|><|LOC_982|><|LOC_263|>"
    "<|LOC_982|><|LOC_500|><|LOC_0|><|LOC_500|>\n"
    "CROWD TO ME, I'LL<|LOC_35|><|LOC_500|><|LOC_804|><|LOC_500|>"
    "<|LOC_804|><|LOC_747|><|LOC_35|><|LOC_747|>\n"
    "COME TO YOU!<|LOC_133|><|LOC_747|><|LOC_771|><|LOC_747|>"
    "<|LOC_771|><|LOC_992|><|LOC_133|><|LOC_992|>"
)

IMG_W, IMG_H = 564, 146


# ---------------------------------------------------------------- parsing

def test_strip_loc_tokens_keeps_text_and_newlines():
    out = strip_loc_tokens(SPOTTING_RAW)
    assert "<|LOC_" not in out
    assert out == ("HEY, KIDS! I FIGURED, IF\nI CAN'T BRING THE BEACH\n"
                   "CROWD TO ME, I'LL\nCOME TO YOU!")
    assert "\n" in out           # переносы строк сохраняются (как в PaddleOCRVL16)


def test_strip_loc_tokens_empty_and_plain():
    assert strip_loc_tokens("") == ""
    assert strip_loc_tokens(None) == ""
    assert strip_loc_tokens("HELLO WORLD") == "HELLO WORLD"


def test_parse_spotting_output_lines_and_boxes():
    lines = parse_spotting_output(SPOTTING_RAW, IMG_W, IMG_H)
    assert len(lines) == 4
    assert [t for t, _ in lines] == [
        "HEY, KIDS! I FIGURED, IF",
        "I CAN'T BRING THE BEACH",
        "CROWD TO ME, I'LL",
        "COME TO YOU!",
    ]
    assert all(q is not None for _, q in lines)


def test_parse_spotting_output_normalized_to_pixels():
    lines = parse_spotting_output(SPOTTING_RAW, IMG_W, IMG_H)
    first = lines[0][1]
    # LOC_987 -> 987/1000*564 = 556.7, LOC_263 -> 263/1000*146 = 38.4
    assert first[0] == pytest.approx([0.0, 0.0], abs=1.0)
    assert first[1] == pytest.approx([556.7, 0.0], abs=1.0)
    assert first[2] == pytest.approx([556.7, 38.4], abs=1.0)
    assert first[3] == pytest.approx([0.0, 38.4], abs=1.0)

    # координаты не выходят за пределы изображения
    for _, quad in lines:
        for x, y in quad:
            assert 0 <= x <= IMG_W
            assert 0 <= y <= IMG_H


def test_parse_spotting_output_stacks_monotonically():
    """Строки идут сверху вниз без наложений — иначе examine_textblk/sort_lines
    перепутает порядок."""
    lines = parse_spotting_output(SPOTTING_RAW, IMG_W, IMG_H)
    tops = [min(p[1] for p in q) for _, q in lines]
    bottoms = [max(p[1] for p in q) for _, q in lines]
    assert tops == sorted(tops)
    for b, t in zip(bottoms[:-1], tops[1:]):
        assert b <= t + 1.0


def test_parse_spotting_output_closed_quad():
    """Модель иногда замыкает контур (5-я точка равна 1-й)."""
    raw = ("BOOM<|LOC_10|><|LOC_10|><|LOC_90|><|LOC_10|><|LOC_90|><|LOC_40|>"
           "<|LOC_10|><|LOC_40|><|LOC_10|><|LOC_10|>")
    lines = parse_spotting_output(raw, 100, 100)
    assert len(lines) == 1
    assert len(lines[0][1]) == 4
    assert lines[0][0] == "BOOM"


def test_parse_spotting_output_truncated_boxes():
    """Обрыв по max_new_tokens: обрезанный хвост не должен ронять парсер."""
    raw = "HELLO THERE<|LOC_0|><|LOC_0|><|LOC_500|><|LOC_0|><|LOC_500|>"
    lines = parse_spotting_output(raw, 200, 100)
    assert len(lines) >= 1
    assert lines[0][0] == "HELLO THERE"
    assert lines[0][1] is None          #Quad не полный -> бокса нет, текст сохранён


def test_parse_spotting_output_orphan_text_merged():
    raw = ("FIRST LINE<|LOC_0|><|LOC_0|><|LOC_900|><|LOC_0|><|LOC_900|><|LOC_100|>"
           "<|LOC_0|><|LOC_100|> TRAILING WITHOUT BOX")
    lines = parse_spotting_output(raw, 100, 50)
    assert len(lines) == 1
    assert lines[0][0] == "FIRST LINE\nTRAILING WITHOUT BOX"
    assert lines[0][1] is not None


def test_parse_spotting_output_plain_text_no_boxes():
    """task=ocr не даёт LOC-токенов: текст отдаётся как есть."""
    raw = "HEY, KIDS!\nI FIGURED IT OUT"
    lines = parse_spotting_output(raw, 100, 100)
    assert [t for t, _ in lines] == ["HEY, KIDS!\nI FIGURED IT OUT"]
    assert join_lines(lines) == raw


def test_normalize_quad_fixes_reading_direction():
    # квад, начатый с правого нижнего угла (обход против часовой)
    pts = [(200.0, 100.0), (0.0, 100.0), (0.0, 0.0), (200.0, 0.0)]
    quad = normalize_quad(pts)
    assert quad is not None
    assert quad[0][0] <= quad[1][0]         # p0 -> p1 читается слева направо
    assert quad[0][1] == pytest.approx(0.0)  # и сверху
    # направление чтения — самая длинная сторона
    assert quad[1][0] - quad[0][0] > quad[2][1] - quad[1][1]


def test_normalize_quad_vertical_text():
    pts = [(100.0, 0.0), (100.0, 200.0), (60.0, 200.0), (60.0, 0.0)]
    quad = normalize_quad(pts)
    assert quad[0][1] <= quad[1][1]         # сверху вниз
    assert quad is not None


def test_normalize_quad_degenerate():
    assert normalize_quad([(5.0, 5.0)] * 4) is None
    assert normalize_quad([(0.0, 0.0), (1.0, 1.0)]) is None


# ---------------------------------------------------------------- module

def _inst(**overrides):
    """Инстанс с собственным params.

    В этом кодеке params — атрибут КЛАССА, а set_param_value мутирует
    вложенный dict, так что updateParam одного инстанса виден всем.
    Тестам нужна изоляция -> перекрываем params на уровне экземпляра.
    """
    inst = PaddleOCRVL18()
    inst.__dict__['params'] = copy.deepcopy(PaddleOCRVL18.params)
    for key, val in overrides.items():
        inst.__dict__['params'][key]['value'] = val
    return inst


def test_class_contract():
    assert PaddleOCRVL18.download_file_list is None       # докачка отключена
    assert PaddleOCRVL18._load_model_keys == {'model', 'processor'}
    inst = PaddleOCRVL18()
    assert inst.model is None and inst.processor is None  # ленивая загрузка


def test_default_model_path_is_hardcoded_18():
    inst = _inst()
    assert inst.params['model_path']['value'] == MODEL_DIR
    assert inst._get_model_dir() == MODEL_DIR
    inst.updateParam('model_path', '  ')
    assert inst._get_model_dir() == MODEL_DIR            # пустой путь -> дефолт
    inst.updateParam('model_path', r'D:\other\ckpt')
    assert inst._get_model_dir() == r'D:\other\ckpt'
    # дефолт другого инстанса не поехал
    assert PaddleOCRVL18().params['model_path']['value'] == MODEL_DIR
    assert PaddleOCRVL18()._get_model_dir() == MODEL_DIR


def test_params_are_class_specific():
    vl18c = pytest.importorskip("modules.ocr.ocr_paddleVL18Color")
    PaddleOCRVL18Color = vl18c.PaddleOCRVL18Color
    assert PaddleOCRVL18Color.params is not PaddleOCRVL18.params
    # вложенные dict-и тоже независимы, иначе смена параметра в одном движке
    # поедет и в другом
    assert (PaddleOCRVL18Color.params['max_new_tokens']
            is not PaddleOCRVL18.params['max_new_tokens'])
    assert vl18c.PaddleOCRVL18Color._load_model_keys == {'model', 'processor', 'mit_model'}


# ------------------------------------------------- blk.lines / bbox обновл.

def _mk_blk():
    blk = TextBlock(
        xyxy=[120, 120, 200, 160],
        lines=[[[120, 120], [200, 120], [200, 160], [120, 160]]],
    )
    # font_size — свойство FontFormat (дефолт 24), в конструкторе TextBlock
    # не задаётся
    blk.font_size = 33
    return blk


# кроп (100,100)-(300,200): две строки в пикселях кропа
_CROP = (100, 100, 300, 200)
_PAGE = (600, 400)
_QUADS = [
    [[0, 0], [190, 0], [190, 45], [0, 45]],
    [[10, 50], [180, 50], [180, 95], [10, 95]],
]
# parse_spotting_output отдаёт (text, quad|None) — это и есть вход _apply_textlines
_PARSED = [("LINE ONE", _QUADS[0]), ("LINE TWO", _QUADS[1])]


def test_apply_textlines_writes_page_coords():
    inst = _inst()
    blk = _mk_blk()
    assert inst._apply_textlines(blk, _PARSED, _CROP, _PAGE) is True
    assert len(blk.lines) == 2
    # кроп-координаты + смещение кропа = координаты страницы
    assert blk.lines[0] == [[100, 100], [290, 100], [290, 145], [100, 145]]
    assert blk.lines[1] == [[110, 150], [280, 150], [280, 195], [110, 195]]
    assert blk.angle == 0
    assert len(blk.distance) == 2
    assert blk.get_text() == "LINE ONE\nLINE TWO"


def test_apply_textlines_text_follows_sorted_lines():
    """examine_textblk сортирует lines по направлению чтения -> n-я строка
    текста обязана остаться со своим боксом."""
    inst = _inst()
    blk = _mk_blk()
    parsed = [("SECOND LINE", _QUADS[1]), ("FIRST LINE", _QUADS[0])]   # модель дала вразнобой
    assert inst._apply_textlines(blk, parsed, _CROP, _PAGE) is True
    assert blk.lines[0] == [[100, 100], [290, 100], [290, 145], [100, 145]]
    assert blk.get_text() == "FIRST LINE\nSECOND LINE"


def test_apply_textlines_skips_entries_without_box():
    inst = _inst()
    blk = _mk_blk()
    parsed = [("WITH BOX", _QUADS[0]), ("NO BOX", None)]
    assert inst._apply_textlines(blk, parsed, _CROP, _PAGE) is True
    assert len(blk.lines) == 1


def test_apply_textlines_box_only_entries():
    inst = _inst()
    blk = _mk_blk()
    parsed = [("", _QUADS[0])]
    assert inst._apply_textlines(blk, parsed, _CROP, _PAGE) is True
    assert len(blk.lines) == 1


def test_apply_textlines_expands_bbox_and_keeps_font_size():
    inst = _inst()
    blk = _mk_blk()
    inst._apply_textlines(blk, _PARSED, _CROP, _PAGE)
    # bbox вырос под строки (xyxy), но не уехал за пределы исходного слева/сверху
    assert blk.xyxy[0] == 100 and blk.xyxy[1] == 100
    assert blk.xyxy[3] == 195
    # боевой размер шрифта не трогаем, измеренный уходит в detected_font_size
    assert blk.font_size == 33
    assert blk.detected_font_size != 33
    assert blk.detected_font_size > 0


def test_apply_textlines_does_not_touch_bounding_rect():
    """_bounding_rect держит геометрию scene-item; OCR его не перекраивает."""
    inst = _inst()
    blk = _mk_blk()
    blk._bounding_rect = [120, 120, 80, 40]
    inst._apply_textlines(blk, _PARSED, _CROP, _PAGE)
    assert blk._bounding_rect == [120, 120, 80, 40]
    assert blk.absBounding_rect() == [120, 120, 200, 160]


def test_apply_textlines_modes():
    inst = _inst(update_textlines='off')
    blk = _mk_blk()
    assert inst._apply_textlines(blk, _PARSED, _CROP, _PAGE) is False
    assert len(blk.lines) == 1                       # линии детектора целы

    inst = _inst(update_textlines='fill_only')
    blk = _mk_blk()
    assert inst._apply_textlines(blk, _PARSED, _CROP, _PAGE) is False
    assert len(blk.lines) == 1

    blk = _mk_blk()
    blk.lines = []
    assert inst._apply_textlines(blk, _PARSED, _CROP, _PAGE) is True
    assert len(blk.lines) == 2


def test_apply_textlines_expansion_off():
    inst = _inst(expand_bbox=False)
    blk = _mk_blk()
    inst._apply_textlines(blk, _PARSED, _CROP, _PAGE)
    assert blk.xyxy == [120, 120, 200, 160]


def test_apply_textlines_clips_to_page_and_drops_degenerate():
    inst = _inst()
    blk = _mk_blk()
    parsed = [
        ("LINE ONE", _QUADS[0]),
        # вырожденная строка (высота 1 px) — должна быть отброшена
        ("THIN", [[0, 50], [180, 50], [180, 51], [0, 51]]),
    ]
    assert inst._apply_textlines(blk, parsed, _CROP, _PAGE) is True
    assert len(blk.lines) == 1

    # кроп у самого края страницы — координаты не вылезают за изображение
    blk = _mk_blk()
    inst._apply_textlines(blk, _PARSED, (500, 350, 600, 400), _PAGE)
    for line in blk.lines:
        for x, y in line:
            assert 0 <= x <= _PAGE[0] - 1
            assert 0 <= y <= _PAGE[1] - 1


def test_apply_textlines_no_quads_is_noop():
    inst = _inst()
    blk = _mk_blk()
    assert inst._apply_textlines(blk, [], _CROP, _PAGE) is False
    assert len(blk.lines) == 1
