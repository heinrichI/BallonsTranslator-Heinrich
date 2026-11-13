r"""
Regression tests для error29 (два краша):

1) `AttributeError: 'NoneType' object has no attribute 'idx'`
   ui/textedit_area.py:748 — Shift+клик по строке панели при живом `checked_list`,
   но `sel_anchor_widget is None`. Якорь сбрасывался безусловно в
   `set_selected_list()` и перевыставлялся только из `to_add` (пустого, если
   канвас не добавил ничего нового — повторное/то же выделение или подмножество).
   Фикс A2: инвариант «anchor ≠ None ⟺ checked_list ≠ ∅» держит `_sync_anchor()`
   (вызывается во всех мутаторах выделения); A1 — страховка в Shift-ветке.

2) `RuntimeError: wrapped C/C++ object of type HorizontalTextDocumentLayout has
   been deleted`
   ui/scene_textlayout.py:941 ← font_auto_adjuster.grow() ← FlowTextBlkItem.
   setVertical() ставит новый layout через doc.setDocumentLayout(), Qt удаляет
   предыдущий, а FontAutoAdjuster кэшировал `layout`/`document` из конструктора.
   Фикс B2: adjuster держит слабую ссылку на владельца и резолвит layout/document
   лениво; мёртвый layout ⇒ пропуск (False), а не исключение.

Run:
    myenv\Scripts\python.exe -m pytest tests/ui/test_error29_anchor_and_vertical.py -v
"""
import os
import sys
import weakref

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from qtpy.QtCore import QEvent, QPointF, Qt
from qtpy.QtGui import QMouseEvent

from utils.textblock import TextBlock
from ui.flow_textitem import FlowTextBlkItem
from ui.scene_textlayout import HorizontalTextDocumentLayout, VerticalTextDocumentLayout
from ui.textedit_area import TextEditListScrollArea, TransPairWidget
from ui.textitem import TextBlkItem


# ── Helpers ──────────────────────────────────────────────────

def _make_blk(xyxy=(0, 0, 400, 200), text="Hi", font_size=24.0):
    x1, y1, x2, y2 = xyxy
    blk = TextBlock([x1, y1, x2, y2])
    blk.lines = [[[x1, y1], [x2, y1], [x2, y2], [x1, y2]]]
    blk.translation = text
    blk.fontformat.size = font_size
    blk.fontformat.font_family = "Arial"
    blk._bounding_rect = [x1, y1, x2 - x1, y2 - y1]
    return blk


def _make_flow_item(scene, xyxy=(0, 0, 400, 200), text="Hi", font_size=24.0):
    item = FlowTextBlkItem(_make_blk(xyxy, text, font_size), idx=0, show_rect=False)
    scene.addItem(item)
    return item


@pytest.fixture
def panel(qapp):
    """TextEditListScrollArea с 4 строками (как после загрузки страницы)."""
    area = TextEditListScrollArea()
    area.pairwidget_list = []
    for i in range(4):
        pw = TransPairWidget(None, i, False)
        area.pairwidget_list.append(pw)
        area.addPairWidget(pw)      #connects check_state_changed
    yield area


def checked_indices(area):
    return sorted(pw.idx for pw in area.checked_list)


def anchor_idx(area):
    return None if area.sel_anchor_widget is None else area.sel_anchor_widget.idx


# ── 1. Панельное выделение: якорь Shift-диапазона ───────────

class TestSelectionAnchor:

    def test_anchor_survives_identical_canvas_selection(self, panel):
        """Канвас прислал тот же набор, что уже отмечен: `to_add` пуст — якорь обязан выжить."""
        panel.set_selected_list([0, 1])
        first = anchor_idx(panel)
        assert first is not None
        panel.set_selected_list([0, 1])
        assert checked_indices(panel) == [0, 1]
        assert anchor_idx(panel) == first, "anchor lost (error29 crash A)"

    def test_anchor_survives_subset_canvas_selection(self, panel):
        """Канвас сузил выделение до подмножества панельного — якорь не должен гаснуть."""
        panel.set_selected_list([0, 1, 2])
        panel.set_selected_list([1])
        assert checked_indices(panel) == [1]
        assert anchor_idx(panel) == 1

    def test_shift_click_after_subset_selection(self, panel):
        """Точный сценарий краша: подмножество с канваса → Shift+клик по строке 3."""
        panel.set_selected_list([0, 1, 2])
        panel.set_selected_list([1])
        panel.on_widget_checkstate_changed(panel.pairwidget_list[3], True, False)
        assert checked_indices(panel) == [1, 2, 3]

    def test_anchor_is_deterministic_for_unsorted_selection(self, panel):
        """Якорь = минимальная строка нового выделения, а не случайный элемент set()."""
        panel.set_selected_list([3, 1, 2])
        assert checked_indices(panel) == [1, 2, 3]
        assert anchor_idx(panel) == 1

    def test_anchor_kept_when_it_stays_selected(self, panel):
        """Shift-диапазон считается от якоря: при пересинхронизации он не должен прыгать."""
        panel.set_selected_list([0])
        panel.on_widget_checkstate_changed(panel.pairwidget_list[2], True, False)
        assert checked_indices(panel) == [0, 1, 2]
        panel.set_selected_list([0, 2])          # anchor 0 всё ещё выбран
        assert anchor_idx(panel) == 0
        # Shift как всегда заменяет выделение диапазоном от якоря (семантика проводника)
        panel.on_widget_checkstate_changed(panel.pairwidget_list[1], True, False)
        assert checked_indices(panel) == [0, 1]

    def test_remove_anchor_widget_resyncs_anchor(self, panel):
        """removeWidget (обе ветки remove_checked) не оставляет якорь-призрак."""
        panel.set_selected_list([0, 1, 2])
        victim = panel.sel_anchor_widget
        for remove_checked in (True, False):
            panel.removeWidget(victim, remove_checked=remove_checked)
            assert panel.sel_anchor_widget is not victim
            if panel.checked_list:
                assert panel.sel_anchor_widget in panel.checked_list
            panel.on_widget_checkstate_changed(panel.pairwidget_list[3], True, False)

    def test_clear_all_selected_clears_anchor(self, panel):
        """Инвариант и в обратную сторону: пустой checked_list ⇒ anchor None."""
        panel.set_selected_list([0, 1])
        panel.clearAllSelected()
        assert panel.checked_list == []
        assert anchor_idx(panel) is None

    def test_shift_click_via_mouse_event(self, panel):
        """Тот же краш через реальную цепочку signal/slot, а не прямой вызов слота."""
        panel.set_selected_list([0, 1])
        panel.set_selected_list([1])
        ev = QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(5, 5), QPointF(5, 5),
                         Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.ShiftModifier)
        panel.pairwidget_list[2].mousePressEvent(ev)
        assert checked_indices(panel) == [1, 2]


# ── 2. Вертикальный режим: layout больше не кэшируется ──────

class TestAdjusterLayoutLifetime:

    def test_vertical_roundtrip_does_not_raise(self, scene):
        """H → V → H: grow() больше не работает по удалённому layout (error29 crash B)."""
        item = _make_flow_item(scene)
        item.setVertical(True)
        assert isinstance(item.layout, VerticalTextDocumentLayout)
        item.setVertical(False)                      # было: RuntimeError в reLayout()
        assert isinstance(item.layout, HorizontalTextDocumentLayout)

    def test_adjuster_resolves_current_layout(self, scene):
        """Adjuster видит Текущий layout владельца, а не тот, что был в конструкторе."""
        item = _make_flow_item(scene)
        adj = item.font_adjuster
        assert adj.layout is item.layout
        item.setVertical(True)
        assert adj.layout is item.layout
        assert isinstance(adj.layout, VerticalTextDocumentLayout)
        item.setVertical(False)
        assert adj.layout is item.layout
        assert isinstance(adj.layout, HorizontalTextDocumentLayout)

    def test_auto_grow_runs_after_roundtrip(self, scene):
        """После round-trip авто-подгонка реально работает («тихий» близнец краша)."""
        item = _make_flow_item(scene, xyxy=(0, 0, 400, 200), text="Hi", font_size=16.0)
        before = item.document().defaultFont().pointSizeF()
        item.setVertical(True)
        item.setVertical(False)
        after = item.document().defaultFont().pointSizeF()
        assert after > before, f"auto-grow did not run after vertical round-trip: {before} → {after}"

    def test_plain_block_roundtrip(self, scene):
        """Plain TextBlkItem (font_adjuster ленивый) — та же история."""
        item = TextBlkItem(_make_blk(text="Hi"), idx=0, show_rect=False)
        scene.addItem(item)
        item._ensure_font_adjuster()
        item.setVertical(True)
        item.setVertical(False)
        assert item.font_adjuster.layout is item.layout
        assert isinstance(item.font_adjuster.grow(), bool)   # no raise

    def test_dead_layout_skips_instead_of_raising(self, scene):
        """Мёртвый C++ layout ⇒ shrink/grow пропускаются (False), без RuntimeError."""
        item = _make_flow_item(scene)
        adj = item.font_adjuster
        dead = item.layout
        item.setVertical(True)                        # Qt удаляет `dead`

        # имитируем «кто-то снова указал adjuster на удалённый layout»
        class _Owner:
            pass

        fake_owner = _Owner()
        fake_owner.layout = dead
        fake_owner.document = item.document
        adj._owner_ref = weakref.ref(fake_owner)
        assert adj.grow() is False
        assert adj.shrink() is False
        del fake_owner

    def test_owner_gone_skips(self, scene):
        """Владелец умер (weakref пуст) — тихий пропуск."""
        item = _make_flow_item(scene)
        adj = item.font_adjuster
        adj._owner_ref = lambda: None
        assert adj.grow() is False
        assert adj.shrink() is False
