"""
Boundary-тест правила зависимостей (Clean Architecture, фаза 0 из
ARCHITECTURE_REFACTOR_PLAN.md).

Запускает AST-скан `scripts/check_import_boundaries.py` и требует:
  1. нет НОВЫХ нарушений (не покрытых WHITELIST);
  2. нет УСТАРЕВШИХ строк WHITELIST (нарушение уже устранено — строка удаляется).

WHITELIST — данные теста: точное множество нарушений на момент фазы 0
(зафиксировано прогонкой сканера, 2026-08-26). Каждая следующая фаза
рефакторинга вычёркивает свои строки:
  - фаза 1 (выполнена): utils/spell_check_engine.py (R2, utils→ui);
  - фаза 2: modules→utils — base.py, ocr_screen_ai.py, prepare_local_files.py,
    trans_eztrans.py, trans_llm_api*.py, detector_stariver.py, aot.py,
    inpaint/base.py, ocr/{base,mit32px,mit48px_ctc,ocr_mit,ocr_oneocr_mitfont,
    ocr_paddleVL16Color,ocr_paddleVL_myColor,ocr_stariver}.py,
    textdetector/{base,ctd/inference,ctd/textmask,detector_comic-*,detector_ysg}.py,
    translators/{base,trans_deeplx}.py — по мере переноса значений в params/env
    (фаза 2) и DTO-границы (фаза 3);
  - фаза 4 (core/): остаток — импорты utils.textblock из ML после переноса
    домена в core/.

Пустой WHITELIST = границы полностью чисты.
"""
import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, Set, Tuple

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_SCANNER = _ROOT / 'scripts' / 'check_import_boundaries.py'


def _load_scanner() -> ModuleType:
    spec = importlib.util.spec_from_file_location('check_import_boundaries', _SCANNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# {файл (относительно корня): {запрещённые-цели, временно разрешённые}}
WHITELIST: Dict[str, Set[str]] = {
    # R3: modules→utils — ML-инфраструктура читает состояние приложения
    # (utils.shared: DEBUG/paths/ON_*, utils.textblock — домен, utils.proj_imgtrans,
    # utils.message — Qt-диалоги, utils.logger). Закрываются фазами 2 (params/env,
    # exceptions вместо диалогов) и 3 (DTO на границе).
    'modules/base.py': {'utils'},
    'modules/inpaint/aot.py': {'utils'},
    'modules/inpaint/base.py': {'utils'},
    'modules/ocr/base.py': {'utils'},
    'modules/ocr/mit32px.py': {'utils'},
    'modules/ocr/mit48px_ctc.py': {'utils'},
    'modules/ocr/ocr_mit.py': {'utils'},
    'modules/ocr/ocr_oneocr_mitfont.py': {'utils'},
    'modules/ocr/ocr_paddleVL16Color.py': {'utils'},
    'modules/ocr/ocr_paddleVL18.py': {'utils'},
    'modules/ocr/ocr_paddleVL18Color.py': {'utils'},
    'modules/ocr/ocr_paddleVL_myColor.py': {'utils'},
    'modules/ocr/ocr_screen_ai.py': {'utils'},
    'modules/ocr/ocr_stariver.py': {'utils'},
    'modules/prepare_local_files.py': {'utils'},
    'modules/textdetector/base.py': {'utils'},
    'modules/textdetector/ctd/inference.py': {'utils'},
    'modules/textdetector/ctd/textmask.py': {'utils'},
    'modules/textdetector/detector_comic-text-and-bubble-detector.py': {'utils'},
    'modules/textdetector/detector_stariver.py': {'utils'},
    'modules/textdetector/detector_ysg.py': {'utils'},
    'modules/translators/base.py': {'utils'},
    'modules/translators/trans_deeplx.py': {'utils'},
    'modules/translators/trans_eztrans.py': {'utils'},
    'modules/translators/trans_llm_api.py': {'utils'},
    'modules/translators/trans_llm_api_transgemma.py': {'utils'},
}


def test_no_new_boundary_violations() -> None:
    scanner = _load_scanner()
    violations, new, _ = scanner.collect_violations(
        whitelist={k: set(v) for k, v in WHITELIST.items()})
    assert not new, (
        'Новые нарушения правила зависимостей (запрещённые импорты): '
        + '; '.join(f'{f}: {", ".join(t)}' for f, t in sorted(new.items()))
    )


def test_whitelist_has_no_stale_entries() -> None:
    scanner = _load_scanner()
    _, _, stale = scanner.collect_violations(
        whitelist={k: set(v) for k, v in WHITELIST.items()})
    assert not stale, (
        'Устаревшие строки whitelist — нарушение устранено, удалите строки: '
        + '; '.join(f'{f}: {", ".join(t)}' for f, t in sorted(stale.items()))
    )