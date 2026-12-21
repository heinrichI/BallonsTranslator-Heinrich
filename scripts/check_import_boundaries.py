"""
check_import_boundaries — AST-скан запрещённых рёбер графа импортов.

Правило зависимостей (Clean Architecture, см. ARCHITECTURE_REFACTOR_PLAN.md §0):

  R1: modules/**  не импортирует ui.* | qtpy*      (ML-инфраструктура не знает GUI)
  R2: utils/**    не импортирует ui.* | qtpy* | modules.*
  R3: modules/**  не импортирует utils.*            (ML не зависит от состояния приложения)

Исключения из сканирования:
  - myenv/, .git/, __pycache__, .pi/, .kilo/, .agents/, data/, fonts/, logs/;
  - tests/**  (тесты — «внешний мир», могут импортировать что угодно);
  - файлы в корне репо (launch.py и пр. — drivers, могут импортировать что угодно).

Запуск:
  myenv\\Scripts\\python.exe scripts/check_import_boundaries.py            # violations + stale whitelist
  myenv\\Scripts\\python.exe scripts/check_import_boundaries.py --report  # все текущие нарушения (для формирования whitelist)
  myenv\\Scripts\\python.exe scripts/check_import_boundaries.py --all     # показать все рёбра между слоями (диагностика)

Выходной код: 0 — нарушений нет, 1 — есть (или устаревший whitelist).
Whitelist живёт в tests/test_architecture_boundaries.py (данные теста):
каждая фаза рефакторинга вычёркивает свои строки; пустой whitelist = границы чисты.
"""

import argparse
import ast
import sys
from pathlib import Path
from typing import Iterator, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent

SKIP_DIRS = {
    'myenv', '.git', '__pycache__', '.pi', '.kilo', '.agents',
    'data', 'fonts', 'logs', 'node_modules',
}

# Слои, которым запрещено импортировать (цель -> набор запрещённых):
RULES = {
    'modules': ('ui', 'qtpy', 'utils'),
    'utils': ('ui', 'qtpy', 'modules'),
}

QT_PREFIXES = ('qtpy', 'PyQt5', 'PyQt6', 'PySide2', 'PySide6')


def iter_py_files() -> Iterator[Tuple[Path, Path]]:
    for path in sorted(ROOT.rglob('*.py')):
        rel = path.relative_to(ROOT)
        parts = rel.parts
        if any(p in SKIP_DIRS for p in parts):
            continue
        if parts[0] == 'tests':
            continue  # тесты — external world
        if len(parts) == 1:
            continue  # корневые файлы — drivers (launch.py и пр.)
        yield path, rel


def resolve_import_target(path: Path, rel: Path, module: Optional[str],
                          level: int) -> Optional[str]:
    """Возвращает корневой пакет-цель импорта ('ui'/'utils'/'modules'/'qtpy'/None)."""
    if level > 0:
        # относительный импорт: базовый пакет = пакет файла
        pkg_parts = list(rel.parts[:-1])  # без имени файла
        for _ in range(level - 1):
            if not pkg_parts:
                return None
            pkg_parts.pop()
        if module:
            target_parts = pkg_parts + module.split('.')
        else:
            target_parts = pkg_parts
    else:
        if not module:
            return None
        target_parts = module.split('.')
    if not target_parts:
        return None
    head = target_parts[0]
    if head in ('ui', 'utils', 'modules'):
        return head
    if head in QT_PREFIXES:
        return 'qtpy'
    return None


def collect_violations(whitelist: Optional[dict] = None
                       ) -> Tuple[dict, dict, dict]:
    """Собирает все нарушения правил.

    whitelist: {rel_path_str: set(запрещённых-целей, разрешённых как известные нарушения)}

    Возврат: (все нарушения {rel: set(целей)}, новые не в whitelist,
    устаревшие строки whitelist).
    """
    violations = {}   # rel -> {(target, line)}
    for path, rel in iter_py_files():
        rel_str = str(rel).replace('\\', '/')
        layer = rel.parts[0]
        forbidden = RULES.get(layer)
        if not forbidden:
            continue
        try:
            tree = ast.parse(path.read_text(encoding='utf-8', errors='replace'), filename=str(path))
        except SyntaxError:
            continue
        found = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module] if node.module else []
            else:
                continue
            for m in mods:
                target = resolve_import_target(path, rel, m, getattr(node, 'level', 0))
                if target in forbidden:
                    found.add(target)
        if found:
            violations[rel_str] = found

    new, stale = {}, {}
    if whitelist is not None:
        for rel_str, targets in violations.items():
            allowed = whitelist.get(rel_str, set())
            bad = targets - allowed
            if bad:
                new[rel_str] = sorted(bad)
        for rel_str, allowed in whitelist.items():
            actual = violations.get(rel_str, set())
            dead = allowed - actual
            if dead:
                stale[rel_str] = sorted(dead)
    return violations, new, stale


def _edge_census() -> None:
    """Все рёбра между слоями (для --all)."""
    edges = {}
    for path, rel in iter_py_files():
        layer = rel.parts[0]
        if layer not in RULES:
            continue
        try:
            tree = ast.parse(path.read_text(encoding='utf-8', errors='replace'), filename=str(path))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
                lvl = 0
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module] if node.module else []
                lvl = node.level
            else:
                continue
            for m in mods:
                t = resolve_import_target(path, rel, m, lvl)
                if t and t != layer:
                    edges.setdefault(f'{layer} -> {t}', set()).add(str(rel).replace('\\', '/'))
    for key in sorted(edges):
        files = sorted(edges[key])
        print(f'{key}: {len(files)} файлов')
        for f in files[:40]:
            print(f'    {f}')


def main() -> int:
    ap = argparse.ArgumentParser(description='Clean Architecture import boundary checker')
    ap.add_argument('--report', action='store_true', help='показать все текущие нарушения (без whitelist)')
    ap.add_argument('--all', action='store_true', help='все рёбра между слоями (диагностика)')
    args = ap.parse_args()

    if args.all:
        _edge_census()
        return 0

    violations, new, stale = collect_violations(whitelist=None)
    if args.report:
        if not violations:
            print('Нарушений нет.')
            return 0
        total = sum(len(v) for v in violations.values())
        print(f'Текущие нарушения: {total} рёбер в {len(violations)} файлах\n')
        for rel in sorted(violations):
            print(f'{rel}: {", ".join(sorted(violations[rel]))}')
        return 0

    # Нормальный режим: whitelist подгружаем из теста (единственный источник правды).
    whitelist = None
    test_file = ROOT / 'tests' / 'test_architecture_boundaries.py'
    if test_file.exists():
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location('test_arch_boundary_wl', test_file)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            whitelist = {k: set(v) for k, v in mod.WHITELIST.items()}
        except Exception as e:  # noqa: BLE001
            print(f'WARNING: не удалось загрузить whitelist из {test_file}: {e}')

    _, new, stale = collect_violations(whitelist=whitelist)
    ok = True
    if new:
        ok = False
        print('НОВЫЕ нарушения (не в whitelist):')
        for rel in sorted(new):
            print(f'  {rel}: {", ".join(new[rel])}')
    if stale:
        ok = False
        print('Устаревшие строки whitelist (нарушение уже не воспроизводится — удалите их):')
        for rel in sorted(stale):
            print(f'  {rel}: {", ".join(stale[rel])}')
    if ok:
        print('OK: все нарушения покрыты whitelist' + ('' if whitelist else ' (whitelist не найден)'))
        return 0
    return 1


if __name__ == '__main__':
    sys.exit(main())