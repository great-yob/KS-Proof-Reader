"""
ui/widgets/review_panel.py — 교정 항목 검토 패널
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
좌측: 원고 미리보기(본문 + 교정 위치 하이라이트)
우측: 교정 제안 카드 — 본문 등장 위치마다 카드 1개(반복 단어는 N개 모두 표출,
      각 카드에 '반복 k/n' 표시). 카드별 수락/거절(분리된 아이콘) + 상태별 카드
      색상 차별화.
반복 일괄 처리: 어떤 반복 카드든 사용자가 수락/거절을 선택하면 같은 단어의
      나머지(사용자가 직접 만지지 않은) 반복 카드에 같은 선택이 자동 전파된다.
      자동 처리된 카드를 반대로 뒤집으면 확인 팝업 후 그 카드만 반대 허용.
용어 일관성 통일: 띄어쓰기 일관성 카드(consistency_flip)는 '개별 항목 수락/거절'이
      아니라 '문서 전체를 어느 표기로 통일할지'의 선택이다. 수락=교정 표기로,
      거절=원문 표기로 통일(반대 방향 교정을 즉시 합성·수락). 두 방향 모두 확인
      팝업을 거치며, 그룹 전체가 함께 움직인다(부분 처리 없음).
적용 실행은 워크스페이스 footer가 트리거한다.
"""

import bisect
import html
import re
import time

from PySide6.QtCore import Qt, Signal, QTimer, QRect, QSize, QPoint, QEvent
from PySide6.QtGui import (
    QTextOption, QPainter, QFont, QColor, QLinearGradient,
    QTextCursor, QTextCharFormat, QTextDocument, QCursor,
)
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QDialog, QPushButton,
    QGraphicsDropShadowEffect, QLineEdit, QStyle, QStyleOptionFrame,
    QScrollArea, QFrame, QTextBrowser, QSplitter, QTextEdit, QLayout, QSizePolicy,
    QApplication, QMenu,
)

from ui.widgets.components import (
    label, sub_label, divider, IconButton,
    AnimatedGradientBorder, soft_breakable as _soft_breakable
)
from ui.styles.theme import current_palette, local_qss, LIGHT
from ui.styles.fonts import SERIF_FAMILY
# 사용자 첨부 사전 카드 식별자 — 이 패널에서 딱 한 가지가 달라진다: **수락 상태로
#   등장하되 그것을 '반복 일괄 처리'로 취급하지 않는다**(_build_occurrences 참조).
#   ⚠ 문자열을 여기 다시 적지 말 것 — 워커·정오표·결과 화면이 같은 값을 보고 분기하므로
#     한 글자만 어긋나도 조용히 어긋난다. 단일 출처는 core/user_dict_file.SOURCE다.
from core.user_dict_file import SOURCE as USER_DICT_SOURCE


_SOURCE_LABEL = {"dict": "사전검증", "ai_typo": "AI 오탈자", "ai_polish": "AI 윤문",
                 "dict_flag": "사전 검수", "spacing": "띄어쓰기", "punct": "문장부호",
                 "user_dict": "사용자 사전"}

# 검수 필요(미등재 dict_flag·저신뢰)는 카테고리와 배타로 한 묶음(반드시 사용자 확인).
REVIEW_CAT = "검수 필요"

# '미적용' 칩 클릭 시 적용/거절 미선택(pending) 카드만 표출하는 특수 필터 토큰.
PENDING_FILTER = "__pending__"


class _GradientTextLabel(QLabel):
    """텍스트에 좌→우 선형 그라디언트를 입히는 QLabel."""

    def __init__(self, text: str, stops: list[tuple[float, str]],
                 font_size: int = 13, font_weight: int = 700,
                 parent: QWidget | None = None):
        super().__init__(text, parent)
        self._stops = stops
        f = self.font()
        f.setPixelSize(font_size)
        f.setWeight(QFont.Weight(font_weight))
        self.setFont(f)
        # 배경 투명 — paintEvent 에서 직접 그린다
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setStyleSheet("background: transparent; color: transparent;")

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setFont(self.font())
        grad = QLinearGradient(0, 0, self.width(), 0)
        for pos, color in self._stops:
            grad.setColorAt(pos, QColor(color))
        p.setPen(Qt.NoPen)
        p.setBrush(grad)
        # drawText 로 글리프 경로를 채운다
        from PySide6.QtGui import QPainterPath, QFontMetrics
        fm = QFontMetrics(self.font())
        path = QPainterPath()
        path.addText(0, fm.ascent(), self.font(), self.text())
        p.fillPath(path, grad)
        p.end()

    def minimumSizeHint(self):
        fm = self.fontMetrics()
        return QSize(fm.horizontalAdvance(self.text()), fm.height())

    def sizeHint(self):
        return self.minimumSizeHint()


def _needs_review(c: dict) -> bool:
    return c.get("source") == "dict_flag" or c.get("confidence") == "low"


def _rep_text(occ: dict) -> str:
    """카드의 '반복 k/N' 표시 문구(반복이 1회뿐이면 빈 문자열=숨김)."""
    return f"반복 {occ['rep_index']}/{occ['rep_total']}" if occ["rep_total"] > 1 else ""


class _Occupancy:
    """겹침 판정용 점유 맵 — '이미 차지한 구간 목록'을 매번 선형 탐색하던 O(등장²)를
    본문 길이만 한 바이트맵으로 바꾼다(구간 하나당 낱말 길이만큼만 읽고 쓴다).

    겹침 해소(_resolve_overlaps)와 미리보기 렌더(_render_with_text)가 같은 규칙을
    쓰므로 한 곳에 둔다. 등장 5,000개 문서에서 겹침 해소 756ms·미리보기 1.9s가
    이 선형 탐색 때문이었다(2026-07-27 실측).
    """
    __slots__ = ("_m",)

    def __init__(self, size: int):
        self._m = bytearray(max(0, size) + 1)

    def hits(self, s: int, e: int) -> bool:
        """[s, e)가 이미 점유된 자리와 겹치는가."""
        return self._m.find(1, s, e) >= 0

    def take(self, s: int, e: int):
        self._m[s:e] = b"\x01" * (e - s)


# 표 칸 안에서는 문단 경계(추출의 '\n\n' → <br><br>)를 한 줄바꿈으로 좁힌다(`_render_span` compact).
_BR_PAIR = re.compile(r"(?:<br>){2}")


# ZWSP 소프트 줄바꿈은 설정 화면(긴 파일명)도 쓰므로 components.soft_breakable로 옮겼다.


class GrowingTextEdit(QTextEdit):
    """카드 폭에 맞춰 줄바꿈(WrapAnywhere)하고 내용 높이만큼 세로로 자라는
    교정값 인라인 입력기 — QLineEdit는 줄바꿈이 안 돼 긴 교정값이 가로로
    잘리던 것을 대체한다. Enter=입력 확정(개행 금지), 포커스 아웃 시
    editingFinished 발신(QLineEdit 인터페이스 호환: text()도 제공)."""

    editingFinished = Signal()

    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self.setAcceptRichText(False)
        self.setTabChangesFocus(True)
        self.setLineWrapMode(QTextEdit.WidgetWidth)
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(2)
        self.setPlainText(text)
        self.textChanged.connect(self._sync_height)
        self._sync_height()

    def text(self) -> str:
        # 개행은 값에 남기지 않는다(교정값은 한 줄 성격 — 붙여넣기 방어).
        return self.toPlainText().replace("\r", "").replace("\n", " ")

    def insertFromMimeData(self, source):
        self.insertPlainText((source.text() or "").replace("\r", "").replace("\n", " "))

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.clearFocus()          # 확정 — editingFinished는 focusOut에서 발신
            return
        super().keyPressEvent(e)

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        self.editingFinished.emit()

    def wheelEvent(self, e):
        e.ignore()                     # 내부 스크롤 없음 — 카드 목록 스크롤로 넘김

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._sync_height()

    def _sync_height(self):
        doc = self.document()
        w = self.viewport().width()
        if w > 0:
            doc.setTextWidth(w)
        # 문서 높이(docMargin 포함) + 크롬(보더·패딩). frameWidth()는 QSS 보더가
        #   있으면 5를 반환해(실제 1px) 높이를 10px 과대계산 → '빈 줄 한 줄'처럼
        #   보였다. 실측 크롬(위젯-뷰포트 높이 차)을 쓰고, 레이아웃 전엔 4로 가정
        #   (QSS: 보더 1px×2 + 패딩 1px×2).
        chrome = self.height() - self.viewport().height()
        if not (2 <= chrome <= 12):
            chrome = 4
        h = int(doc.size().height()) + chrome
        h = max(h, self.fontMetrics().height() + chrome)
        if h != self.height():
            self.setFixedHeight(h)


class GradientPillFrame(QFrame):
    """가로 그라디언트 **테두리**를 두른 완전 타원(pill) 카드.

    Qt QSS는 `border-color`에 `qlineargradient`를 받지 않으므로 직접 그린다:
    바깥 라운드렉트를 그라디언트로 채우고, 그보다 `border`만큼 작은 라운드렉트를
    표면색으로 덮어 테두리만 남긴다. 반지름은 **높이의 절반**이라 높이가 바뀌어도
    (검색줄은 `_align_search_row`가 높이를 조절한다) 항상 완전한 타원을 유지한다.

    ⚠ `super().paintEvent()`를 부르지 않는다 — 부르면 전역 QSS의 `QWidget` 배경이
    이 그림 위에 사각형으로 덮인다. 자식 위젯은 각자 그려지므로 영향 없다.
    """

    def __init__(self, stops: list[tuple[float, str]], border: int = 2, parent=None):
        super().__init__(parent)
        self._stops = stops
        self._border = border
        self.setAttribute(Qt.WA_StyledBackground, False)

    def paintEvent(self, event):
        from PySide6.QtCore import QRectF
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        grad = QLinearGradient(r.left(), 0, r.right(), 0)
        for pos, color in self._stops:
            grad.setColorAt(pos, QColor(color))
        p.setPen(Qt.NoPen)
        p.setBrush(grad)
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        b = self._border
        inner = r.adjusted(b, b, -b, -b)
        p.setBrush(QColor(current_palette()["surface"]))
        p.drawRoundedRect(inner, inner.height() / 2, inner.height() / 2)
        p.end()


class HintLineEdit(QLineEdit):
    """포커스가 오면 안내문이 사라지고 **커서만 깜빡이는** 검색 입력기.

    QLineEdit의 `placeholderText`를 쓰지 않는 이유: Qt6의 placeholder는 포커스가
    와도 글자가 비어 있는 한 그대로 남는다. '커서를 놓으면 안내문이 사라진다'는
    요구를 만족시키려면 표시 시점을 직접 정해야 한다. 안내문 라벨을 입력기의
    **자식으로 얹고** 마우스 이벤트를 통과시킨다 — 위젯을 나란히 두고 교대로
    숨기는 방식은 안내문을 클릭했을 때 입력기가 포커스를 못 받는다.

    ⚠ 안내문 x좌표는 상수로 두지 말 것 — QSS 패딩·프레임 두께·스타일에 따라 글자
    시작점이 달라진다. `cursorRect()`도 쓰면 안 된다: 그건 커서 **다시 그릴 영역**이라
    좌우로 5px씩 부풀려져 있어(Qt `QWidgetLineControl::cursorRect`) 안내문이 입력기
    왼쪽 밖으로 3px 삐져나갔다(실측). 스타일에 직접 묻는 `SE_LineEditContents`를 쓴다.
    """

    def __init__(self, hint: str, font_size: int = 14, parent=None):
        super().__init__(parent)
        self._hint = QLabel(hint, self)
        f = self._hint.font()
        f.setPixelSize(font_size)
        f.setWeight(QFont.Weight(600))
        self._hint.setFont(f)
        self._hint.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.textChanged.connect(lambda *_: self._sync_hint())

    def set_hint_color(self, color: str):
        self._hint.setStyleSheet(
            f"QLabel {{ color: {color}; background: transparent; border: none; }}")
        self._sync_hint()

    # QLineEdit이 내용 사각형 안에서 글자를 그리기 전에 더하는 가로 여백
    #   (QLineEditPrivate::horizontalMargin). 실측으로 확인 — 입력한 글자의 첫 잉크가
    #   x=2에서 시작한다. 어긋나도 2px이라 무해하므로 상수로 둔다.
    _TEXT_MARGIN = 2

    def _text_left(self) -> int:
        opt = QStyleOptionFrame()
        self.initStyleOption(opt)
        r = self.style().subElementRect(QStyle.SubElement.SE_LineEditContents, opt, self)
        return max(0, r.left() + self.textMargins().left() + self._TEXT_MARGIN)

    def _sync_hint(self):
        show = not self.hasFocus() and not self.text()
        self._hint.setVisible(show)
        if not show:
            return
        sz = self._hint.sizeHint()
        self._hint.resize(sz)
        self._hint.move(self._text_left(),
                        max(0, (self.height() - sz.height()) // 2))

    def focusInEvent(self, e):
        super().focusInEvent(e)
        self._sync_hint()

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        self._sync_hint()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._sync_hint()

    def showEvent(self, e):
        super().showEvent(e)
        self._sync_hint()


def _display_category(c: dict) -> str:
    """카드/집계 공통 카테고리 — 검수 필요는 카테고리보다 우선(배타 집계)."""
    if _needs_review(c):
        return REVIEW_CAT
    return c.get("category") or _SOURCE_LABEL.get(c.get("source", "dict"), "교정")


def _pill_qss(pal: dict, kind: str) -> str:
    """집계칩·카드 카테고리 배지 공통 알약(pill) 스타일 — 라운드풀·색/글자색 통일.

    kind: 'primary'(전체/활성 필터) · 'review'(검수 필요) ·
          'review_active'(선택된 검수 — 진한 경고색+흰글씨) · 'normal'(그 외).
    """
    # bd=테두리색. normal·review는 카드 배경과 잘 구분되도록 대비 테두리를 둔다.
    #   primary·review_active는 배경색과 같은 색 테두리를 둬(보이지 않음) 박스 크기만 통일.
    if kind == "primary":
        fg, bg = pal["accent_fg"], pal["accent"]
        bd = bg
    elif kind == "review_active":
        fg, bg = "#FFFFFF", pal.get("warning_strong", pal["warning"])
        bd = bg
    elif kind == "review":
        fg, bg = pal["warning"], pal.get("warning_bg", pal["surface_alt"])
        bd = pal.get("warning_border", pal["warning"])
    else:
        fg, bg = pal["text_sub"], pal["surface_alt"]
        bd = pal["border_strong"]
    return (f"color:{fg}; background:{bg}; border:1px solid {bd}; border-radius:11px; "
            f"padding:3px 11px; font-size:12px; font-weight:400;")


def _outline_pill_qss(color: str, border_color: str = None) -> str:
    """배경 없는(테두리만) 알약 칩 — 글자색=color, 테두리=border_color(없으면 color).

    color는 팔레트에서 받은 테마 대응 색(예: text=흰/검, success=녹, error=적, info=청).
    글자는 레귤러(font-weight:400) — 숫자만 <b>로 볼드 처리한다(_count_html).
    """
    bd = border_color or color
    return (f"color:{color}; background:transparent; border:1px solid {bd}; "
            f"border-radius:11px; padding:3px 11px; font-size:12px; font-weight:400;")


def _ghost_pill_qss(pal: dict, fg: str) -> str:
    """배경=고스트, 글자색만 지정하는 알약 칩(적용/거절/직접수정용).

    surface_alt보다 한 단계 진한 surface_hover를 써서 라이트(흰 배경)·다크 양쪽에서
    카드 배경과 대비가 더 또렷하게(=더 잘 보이게) 한다.
    """
    bg = pal.get("surface_hover", pal["surface_alt"])
    return (f"color:{fg}; background:{bg}; border:none; "
            f"border-radius:11px; padding:3px 11px; font-size:12px; font-weight:400;")


def _count_html(prefix: str, n: int, suffix: str = "건") -> str:
    """칩 텍스트 — 라벨은 레귤러, 숫자 n만 볼드(<b>). 3-6 요구."""
    import html as _h
    return f"{_h.escape(prefix)}<b>{n}</b>{_h.escape(suffix)}"


class FlowLayout(QLayout):
    """좌→우로 채우다 폭이 모자라면 다음 줄로 넘기는 레이아웃(칩 줄바꿈용).

    각 아이템은 sizeHint 너비를 그대로 가져 글자가 잘리지 않는다. 컨테이너 위젯의
    sizePolicy에 heightForWidth를 켜면 줄 수에 맞춰 높이가 동적으로 늘어난다.
    """
    def __init__(self, parent=None, hspacing=6, vspacing=6):
        super().__init__(parent)
        self._items = []
        self._hspace = hspacing
        self._vspace = vspacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index):
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientations(Qt.Orientation(0))

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for it in self._items:
            size = size.expandedTo(it.minimumSize())
        return size

    def _do_layout(self, rect, test_only):
        x, y, line_h = rect.x(), rect.y(), 0
        right = rect.right()
        for it in self._items:
            w, h = it.sizeHint().width(), it.sizeHint().height()
            next_x = x + w
            if next_x > right and line_h > 0:
                x = rect.x()
                y = y + line_h + self._vspace
                next_x = x + w
                line_h = 0
            if not test_only:
                it.setGeometry(QRect(QPoint(x, y), it.sizeHint()))
            x = next_x + self._hspace
            line_h = max(line_h, h)
        return y + line_h - rect.y()


class DeltaScrollSync:
    """두 스크롤바 간의 절대값이 아닌 상태 변화량(delta)만 동기화하여 서로 다른 길이를 가진 텍스트 뷰가 각각의 앵커 위치를 유지하며 스크롤되도록 함."""
    def __init__(self, sb1, sb2):
        self.sb1 = sb1
        self.sb2 = sb2
        self.sb1_last = sb1.value()
        self.sb2_last = sb2.value()
        self.active = False
        self.suspended = False

        self.sb1.valueChanged.connect(self.on_sb1_changed)
        self.sb2.valueChanged.connect(self.on_sb2_changed)

    def on_sb1_changed(self, val):
        if self.active or self.suspended:
            if self.suspended:
                self.sb1_last = val
            return
        self.active = True
        delta = val - self.sb1_last
        self.sb1_last = val
        
        new_val2 = self.sb2.value() + delta
        self.sb2.setValue(new_val2)
        self.sb2_last = self.sb2.value()
        self.active = False

    def on_sb2_changed(self, val):
        if self.active or self.suspended:
            if self.suspended:
                self.sb2_last = val
            return
        self.active = True
        delta = val - self.sb2_last
        self.sb2_last = val
        
        new_val1 = self.sb1.value() + delta
        self.sb1.setValue(new_val1)
        self.sb1_last = self.sb1.value()
        self.active = False
        
    def suspend(self):
        self.suspended = True
        
    def resume(self):
        self.sb1_last = self.sb1.value()
        self.sb2_last = self.sb2.value()
        self.suspended = False


# ══════════════════════════════════════════════════════════════
# 라이트 고정 카드 표면 — 확인 팝업(LightConfirmDialog)과 토스트가 공유한다.
#   앱이 다크 모드여도 항상 라이트: 전역 QSS를 이기도록 모든 시각 속성을
#   objectName 선택자(#lcd*)로 다시 선언한다. 두 위젯은 서로 다른 트리에서
#   각자 로컬 stylesheet로 쓰므로 objectName이 겹쳐도 무해하다.
# ══════════════════════════════════════════════════════════════
LIGHT_CARD_QSS = f"""
    QFrame#lcdBox {{ background:{LIGHT['surface']};
                     border:1px solid {LIGHT['border']}; border-radius:12px; }}
    QLabel#lcdTitle {{ color:{LIGHT['text']}; background:transparent; border:none;
                       font-size:15px; font-weight:700; }}
    QFrame#lcdLine {{ background:{LIGHT['border']}; border:none; }}
    QLabel#lcdMsg {{ color:{LIGHT['text_sub']}; background:transparent; border:none;
                     font-size:13px; font-weight:400; }}
"""

_CARD_MIN_W = 320
_CARD_MAX_W = 460


def build_light_card(title: str, message: str, margins=(22, 18, 22, 18)):
    """헤드타이틀 + 구분선 + 본문 한 줄로 된 라이트 고정 카드 — (box, title_lbl, msg_lbl).

    호출자가 box.layout()에 버튼 행 등을 이어 붙일 수 있다. 스타일시트는 붙이지
    않는다(호출자가 LIGHT_CARD_QSS를 자신의 트리에 적용).
    """
    box = QFrame()
    box.setObjectName("lcdBox")
    shadow = QGraphicsDropShadowEffect(box)
    shadow.setBlurRadius(34)
    shadow.setOffset(0, 8)
    shadow.setColor(QColor(0, 0, 0, 90))
    box.setGraphicsEffect(shadow)

    lay = QVBoxLayout(box)
    lay.setContentsMargins(*margins)
    lay.setSpacing(0)

    title_lbl = QLabel(title)
    title_lbl.setObjectName("lcdTitle")
    # 크기 계산(sizeHint·fontMetrics)은 QSS의 font-size를 반영하지 않는다 —
    #   폭 산출이 필요한 라벨은 QFont로도 같은 크기를 직접 지정한다.
    tf = title_lbl.font()
    tf.setPixelSize(15)
    tf.setWeight(QFont.Weight(700))
    title_lbl.setFont(tf)
    lay.addWidget(title_lbl)
    lay.addSpacing(13)

    line = QFrame()
    line.setObjectName("lcdLine")
    line.setFixedHeight(1)
    lay.addWidget(line)
    lay.addSpacing(16)

    msg_lbl = QLabel(message)
    msg_lbl.setObjectName("lcdMsg")
    msg_lbl.setWordWrap(True)
    msg_lbl.setTextFormat(Qt.PlainText)
    mf = msg_lbl.font()
    mf.setPixelSize(13)
    msg_lbl.setFont(mf)
    set_card_msg_width(msg_lbl, message)
    lay.addWidget(msg_lbl)
    return box, title_lbl, msg_lbl


def set_card_msg_width(msg_lbl: QLabel, message: str):
    """wordWrap 라벨은 sizeHint 폭이 최소값으로 붕괴해(실측 230px) 한 줄 문구가
    3줄로 접힌다 — 실제 글자 폭을 재서 [_CARD_MIN_W, _CARD_MAX_W] 폭을 보장한다."""
    natural = msg_lbl.fontMetrics().horizontalAdvance(message) + 8
    msg_lbl.setMinimumWidth(max(min(natural, _CARD_MAX_W), _CARD_MIN_W))
    msg_lbl.setMaximumWidth(_CARD_MAX_W)


class LightConfirmDialog(QDialog):
    """라이트 테마 고정 프레임리스 확인 팝업(용어 일관성 통일 등).

    · 앱이 다크 모드여도 항상 라이트 — 전역 QSS는 objectName 로컬 선택자로 덮는다.
    · 헤드타이틀을 본문 안에 직접 그리므로 OS 타이틀바 색(다크 프레임)에 좌우되지 않는다.
    · 기본 버튼 = '확인'(강조), Esc/취소 = 거부.
    · alt_text를 주면 두 버튼 사이에 세 번째 행동 버튼을 둔다(`choose`가 "alt"를 돌려준다)
      — 일괄 결정 팝업의 '이 곳만 수락/거절'.
    """

    def __init__(self, parent, title: str, message: str,
                 yes_text: str = "확인", no_text: str = "취소", alt_text: str = None):
        super().__init__(parent)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setModal(True)
        self.setWindowTitle(title)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 20, 20, 20)   # 그림자 여백
        outer.setSpacing(0)

        box, _title_lbl, _msg_lbl = build_light_card(title, message)
        outer.addWidget(box)

        lay = box.layout()
        lay.addSpacing(20)
        btns = QHBoxLayout()
        btns.setContentsMargins(0, 0, 0, 0)
        btns.setSpacing(8)
        btns.addStretch()
        # 어느 버튼으로 닫혔나 — Esc·닫기는 None으로 남는다(`choose` 참조).
        self.choice = None
        no_btn = QPushButton(no_text)
        no_btn.setObjectName("lcdNo")
        no_btn.setCursor(Qt.PointingHandCursor)
        no_btn.setAutoDefault(False)
        no_btn.clicked.connect(lambda: (setattr(self, "choice", "no"), self.reject()))
        yes_btn = QPushButton(yes_text)
        yes_btn.setObjectName("lcdYes")
        yes_btn.setCursor(Qt.PointingHandCursor)
        yes_btn.setDefault(True)
        yes_btn.clicked.connect(lambda: (setattr(self, "choice", "yes"), self.accept()))
        btns.addWidget(no_btn)
        if alt_text:
            # 생김새는 '취소'와 같은 보조 버튼 — 기본(강조) 행동은 여전히 yes 하나다.
            alt_btn = QPushButton(alt_text)
            alt_btn.setObjectName("lcdNo")
            alt_btn.setCursor(Qt.PointingHandCursor)
            alt_btn.setAutoDefault(False)
            alt_btn.clicked.connect(lambda: (setattr(self, "choice", "alt"), self.reject()))
            btns.addWidget(alt_btn)
        btns.addWidget(yes_btn)
        lay.addLayout(btns)

        # 라이트 팔레트 고정 — 전역(앱) QSS의 QLabel/QPushButton 규칙을 덮도록
        #   모든 시각 속성을 objectName 선택자로 명시한다.
        self.setStyleSheet(LIGHT_CARD_QSS + f"""
            QPushButton#lcdNo {{ color:{LIGHT['text_sub']}; background:{LIGHT['surface']};
                                 border:1px solid {LIGHT['border_strong']}; border-radius:7px;
                                 padding:8px 18px; font-size:13px; font-weight:500; }}
            QPushButton#lcdNo:hover {{ background:{LIGHT['surface_alt']}; }}
            QPushButton#lcdYes {{ color:{LIGHT['accent_fg']}; background:{LIGHT['accent']};
                                  border:1px solid {LIGHT['accent']}; border-radius:7px;
                                  padding:8px 22px; font-size:13px; font-weight:700; }}
            QPushButton#lcdYes:hover {{ background:{LIGHT['accent_hover']};
                                        border-color:{LIGHT['accent_hover']}; }}
            QPushButton#lcdYes:pressed {{ background:{LIGHT['accent_press']};
                                          border-color:{LIGHT['accent_press']}; }}
        """)
        self.adjustSize()

    def showEvent(self, e):
        super().showEvent(e)
        # 앱 창 정중앙 — 프레임리스라 OS가 위치를 잡아 주지 않는다.
        host = self.parent().window() if self.parent() else None
        if host is not None:
            geo = host.frameGeometry()
            self.move(geo.center() - self.rect().center())

    @classmethod
    def ask(cls, parent, title: str, message: str,
            yes_text: str = "확인", no_text: str = "취소") -> bool:
        dlg = cls(parent, title, message, yes_text, no_text)
        ok = dlg.exec() == QDialog.Accepted
        dlg.deleteLater()
        return ok

    @classmethod
    def choose(cls, parent, title: str, message: str,
               yes_text: str = "확인", no_text: str = "취소", alt_text: str = None):
        """두 버튼이 **둘 다 행동**일 때 — "yes" / "no" / None(Esc·닫기 = 아무것도 안 함).
        alt_text를 주면 그 버튼은 "alt"다.

        `ask`는 '아니오'와 Esc를 구분하지 않는다. 두 버튼이 '이어서 검토'와 '새로 분석'처럼
        각자 일을 시키면 Esc가 그중 하나(새 분석 = AI 재호출)로 읽히면 안 된다.
        """
        dlg = cls(parent, title, message, yes_text, no_text, alt_text)
        dlg.exec()
        choice = dlg.choice
        dlg.deleteLater()
        return choice


class ReviewPanel(QWidget):
    counts_changed = Signal(int, int, int)   # pending, accepted, total (고유 단어 기준)
    # '표기 일관성 제안' 단계의 카운트(대기, 수락, 전체) — 가족 카드 기준.
    consistency_counts_changed = Signal(int, int, int)

    # ── 카드 점진 로딩 튜닝 (2026-07-21 실측 기반) ────────────────────────
    #   카드 1장 = 생성 4.1ms + 삽입·레이아웃 ~4ms, 그리고 **배치 1회마다 ~30ms
    #   고정비**(전체 목록 레이아웃 패스)가 붙는다. 그래서 50장 배치 = ~433ms 프리즈,
    #   반대로 1장씩 쪼개면 장당 33ms라 총량이 폭증한다 — 배치 크기만으론 못 푼다.
    #   해법: ① 첫 배치는 화면을 채울 만큼만 ② 나머지는 **사용자가 조작하지 않는 틈**에
    #   프리페치(조작 즉시 중단) ③ 그래도 바닥에 닿으면 작은 배치로 즉시 보충.
    _INITIAL_CARDS = 10     # 첫 화면(카드 ~4장 보임)을 채우고 조금 남는 정도
    _SCROLL_CHUNK = 8       # 프리페치보다 빨리 내려갔을 때 즉시 보충
    _IDLE_CHUNK = 4         # 유휴 프리페치 1틱 — 고정비가 크므로 잘게 쪼개도 이득 없음
    _IDLE_TICK_MS = 30      # 틱 간격(UI가 숨 쉴 틈)
    _IDLE_QUIET_MS = 250    # 마지막 조작 후 이만큼 조용해야 프리페치 재개
    _PREFETCH_AHEAD = 2     # 화면 아래로 유지할 여유분(뷰포트 높이 배수)
    # 미리보기 재렌더 병합 간격. 원가의 96%가 Qt setHtml(문서 파싱+레이아웃)이라
    #   파이썬 쪽을 아무리 줄여도 클릭당 수백 ms가 남는다(실측 18만자·등장 3,830에서
    #   475ms 중 setHtml 455ms). 카드를 연달아 처리할 때 매번 문서를 새로 조판하지 않고
    #   마지막 조작 뒤 한 번만 그린다 — 클릭 반응은 카드 색 변경으로 즉시 돌려준다.
    _PREVIEW_DEBOUNCE_MS = 80

    # ── 원문 검색줄 ────────────────────────────────────────────────────
    #   _SEARCH_H0는 첫 프레임용 근사치일 뿐이다 — 실제 높이는 _align_search_row가
    #   두 구분선의 y를 재서 정한다(글꼴·DPI·칩 줄 수에 따라 달라지므로).
    _SEARCH_H0 = 54
    _SEARCH_MIN_H = 40
    _SEARCH_GAP = 14        # 검색줄 ↔ 원문/교정문 칸 사이 여백
    _SEARCH_DEBOUNCE_MS = 160
    # 한 글자만 넣어도 문서 전체가 걸리는 질의가 있어 상한을 둔다(형광펜 수만 개는
    #   그리는 비용이 크고 '몇 번째'라는 안내도 의미를 잃는다).
    _SEARCH_MAX_HITS = 2000
    _SEARCH_TOP_PAD = 6     # 찾은 낱말을 맨 위에 놓을 때 남기는 윗여백
    # 검색줄 생김새 — 테두리 그라디언트는 안내문이 쓰던 그 색 그대로다.
    _SEARCH_STOPS = [(0.0, "#A88BFF"), (0.5, "#5BB3FF"), (1.0, "#3DD9D6")]
    _SEARCH_BORDER = 1
    _SEARCH_ICON = 22       # 돋보기(선 굵기는 stroke_width=2.4)
    _SEARCH_BTN = 26        # ↑/↓/✕ 원형 버튼 지름(전역 icon 버튼 32보다 작게)
    _SEARCH_BTN_ICON = 14

    def __init__(self, parent=None):
        super().__init__(parent)
        self._corrections = []   # 고유 교정 목록(적용/카운트용)
        self._occ = []           # 등장 위치별 항목(카드 1:1)
        # 겹침 쌍 캐시(_overlap_pairs) — 등장이 늘거나 새로 만들어지면 비운다.
        self._ov_pairs = None
        self._cards = []
        self._options = {}
        self._full_text = ""
        self._note_ranges = []     # 각주 구간(표시 구분용 — 오프셋은 불변)
        self._tables = []          # 표 배치(표시 전용 — core/hwp_tables)
        # 등장 식별자 — 카드/미리보기 앵커는 **등장의 목록 인덱스가 아니라 uid**로 묶는다.
        #   인덱스로 묶으면 역방향 교정 합류(_apply_unify)로 목록이 재정렬될 때마다 모든
        #   카드의 id가 어긋나 '전량 재생성' 말고는 정합을 맞출 방법이 없었다(성능 원인).
        self._uid_seq = 0
        self._occ_pos = {}        # uid → self._occ 내 인덱스
        self._active_occ_id = None
        self._flip_cache = {}     # (original, corrected) → _flip_info 결과
        # '표기 일관성 제안' 단계 — 교정 카드 그리드를 **가족 카드**로 갈아 끼운 상태.
        #   _batch_flip은 가족 수락을 한꺼번에 반영하는 동안 카드/미리보기 갱신을 멈추는
        #   가드다(가족 하나가 낱말 여러 개를 뒤집으므로 낱말마다 다시 그리면 프리즈).
        self._fam_mode = False
        self._families = []
        self._fam_cards = []
        self._fam_all = []         # 갈리지 않은 계열까지 — 통일이 그걸 깨뜨리는지 검사(plan ②)
        self._fam_words = []       # 겹치는 낱말(두 계열이 다르게 요구) = 낱말 카드
        self._word_cards = []
        self._fam_word_choices = {}  # base → 방향. 낱말 카드에서 사용자가 고른 표기
        self._fam_decided = {}     # 계열 key → 지난 회차 결정(재검토에서 다시 묻지 않는다)
        self._fam_blocked = []     # 다른 계열의 표기를 깨뜨려 손대지 않은 낱말(적용 후 보고)
        self._fam_broken = []      # 2차~: 사용자가 알고 다른 계열을 가른 낱말(적용 후 보고)
        self._fam_round = 0        # 표기 일관성 검토 회차(2단계 재검토)
        self._fam_resume = None    # 표기 일관성 단계에 들어오기 직전 상태(검토 저장용)
        self._batch_flip = False
        # 미리보기 재렌더 병합 타이머(_refresh_preview(defer=True) 참조) — _refresh_preview가
        #   무조건 참조하므로 UI보다 먼저 만든다.
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.timeout.connect(self._refresh_preview)
        # 원문 검색 상태 — 두 뷰의 문서 좌표는 서로 다르므로(수락한 교정이 글자를
        #   바꾼다) 뷰마다 따로 찾는다. _search_idx는 원문 쪽 목록의 인덱스.
        self._search_query = ""
        self._search_hits = {"src": [], "prv": []}   # 뷰별 [(start, end), …]
        self._search_idx = -1
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.timeout.connect(self._run_search)
        self._build_ui()
        self._build_toast()

    def _new_uid(self) -> int:
        self._uid_seq += 1
        return self._uid_seq

    def _reindex_occ(self):
        """uid → 인덱스 표 갱신 — self._occ를 정렬·삽입한 직후 반드시 호출."""
        self._occ_pos = {o["uid"]: i for i, o in enumerate(self._occ)}

    # ══════════════════════════════════════════════
    # UI
    # ══════════════════════════════════════════════
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 24, 24, 24)
        root.setSpacing(0)
        root.addWidget(self._build_body(), 1)
        self._apply_card_theme()
        self._apply_search_theme()

    def _build_body(self) -> QSplitter:
        """검색줄 + 원문|교정문 을 한 칸으로 묶고, 그 옆에 카드 칸.

        ⚠ 스플리터가 **2단(안쪽에 또 2단)**인 이유는 오직 검색줄 때문이다. 3단
        하나에 검색줄을 통째로 얹으면 검색줄이 세 칸을 **모두** 밀어 내려, 원문
        구분선과 교정 제안 구분선의 높이 차가 영원히 그대로다(실측: 검색줄을
        543px까지 키워도 차이 68px 고정). 검색줄이 앞의 두 칸만 밀어야 정렬이 성립한다.
        """
        inner = QSplitter(Qt.Horizontal)      # 원문 | 교정문
        inner.setHandleWidth(16)
        inner.setStyleSheet("QSplitter::handle { background: transparent; }")
        inner.setChildrenCollapsible(False)
        for wdg in (self._build_source_panel(), self._build_preview_panel()):
            wdg.setMinimumWidth(140)
            inner.addWidget(wdg)
        for i in range(2):
            inner.setStretchFactor(i, 1)
        inner.setSizes([10000, 10000])
        inner.splitterMoved.connect(lambda *_: self._equalize_splitter())
        self._inner_splitter = inner

        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(0)
        lv.addWidget(self._build_search_row())
        lv.addSpacing(self._SEARCH_GAP)
        lv.addWidget(inner, 1)
        left.setMinimumWidth(296)             # 두 칸 최소(140×2) + 핸들

        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(16)
        splitter.setStyleSheet("QSplitter::handle { background: transparent; }")
        splitter.setChildrenCollapsible(False)
        cards = self._build_card_panel()
        cards.setMinimumWidth(140)
        splitter.addWidget(left)
        splitter.addWidget(cards)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([20000, 10000])
        # 3단 1:1:1 항상 유지 — 사용자가 핸들을 드래그하면 즉시 균등 복원.
        splitter.splitterMoved.connect(lambda *_: self._equalize_splitter())
        self._splitter = splitter
        return splitter

    # ══════════════════════════════════════════════
    # 원문 검색줄
    # ══════════════════════════════════════════════
    def _build_search_row(self) -> QWidget:
        """원문·교정문 **두 칸 위**에만 걸치는 검색줄(카드 칸은 위까지 꽉 찬다).

        가로 폭은 바깥 스플리터의 왼쪽 칸이 정해 준다(= 원문 + 핸들 + 교정문).
        높이는 `_align_search_row`가 두 구분선을 재서 정한다.
        """
        row = QWidget()
        rl = QHBoxLayout(row)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)

        # 완전 타원(pill) + 안내문 그라디언트와 같은 색의 테두리.
        bar = GradientPillFrame(self._SEARCH_STOPS, border=self._SEARCH_BORDER)
        bar.setObjectName("ksSearchBar")
        bl = QHBoxLayout(bar)
        # ⚠ 좌우 여백은 타원 끝단의 곡률(=높이의 절반)을 피해야 글자가 테두리에
        #   붙지 않는다 — 모서리 14px 사각형이던 때보다 넉넉히 준다.
        bl.setContentsMargins(26, 0, 16, 0)
        bl.setSpacing(11)

        # 돋보기 — 카드 칸 헤더의 ✦와 같은 브랜드 보라(#7B5CFF). 팔레트 토큰이 아니라
        #   테마와 무관한 고정색이므로 refresh_theme 대상이 아니다(일반 QLabel).
        self._search_icon = QLabel()
        self._search_icon.setFixedSize(self._SEARCH_ICON, self._SEARCH_ICON)
        self._search_icon.setStyleSheet("background: transparent; border: none;")
        from ui.styles.icons import pixmap as _icon_pixmap
        self._search_icon.setPixmap(_icon_pixmap(
            "search", "#7B5CFF", self._SEARCH_ICON, stroke_width=2.4))
        bl.addWidget(self._search_icon)

        self._search_input = HintLineEdit("검색할 단어를 입력해 주세요", font_size=14)
        self._search_input.setObjectName("ksSearchInput")
        self._search_input.setClearButtonEnabled(False)
        # ⚠ ClickFocus — StrongFocus면 검토 화면에 들어서는 순간 Qt가 포커스 체인의
        #   첫 위젯인 이 입력기에 자동으로 포커스를 준다. 그러면 안내문이 곧바로
        #   사라져(포커스=안내문 숨김) 사용자는 이 칸이 무엇인지 한 번도 못 본다.
        self._search_input.setFocusPolicy(Qt.ClickFocus)
        # 세로로 꽉 채운다 — QLineEdit의 기본 세로 정책은 Fixed라 54px 줄 안에서
        #   18px만 차지해, 클릭으로 포커스를 줄 수 있는 띠가 가운데 18px뿐이었다.
        self._search_input.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._search_input.textChanged.connect(self._on_search_text)
        self._search_input.returnPressed.connect(lambda: self._search_step(1))
        self._search_input.installEventFilter(self)
        bl.addWidget(self._search_input, 1)

        self._search_count = QLabel("")
        self._search_count.setObjectName("ksSearchCount")
        bl.addWidget(self._search_count)

        self._search_prev_btn = IconButton(
            "chevron-up", tooltip="이전 검색 결과 (Shift+Enter)",
            size=self._SEARCH_BTN_ICON, on_click=lambda: self._search_step(-1))
        self._search_next_btn = IconButton(
            "chevron-down", tooltip="다음 검색 결과 (Enter)",
            size=self._SEARCH_BTN_ICON, on_click=lambda: self._search_step(1))
        self._search_clear_btn = IconButton(
            "x", tooltip="검색어 지우기 (Esc)",
            size=self._SEARCH_BTN_ICON, on_click=self._clear_search)
        for b in (self._search_prev_btn, self._search_next_btn, self._search_clear_btn):
            b.setObjectName("ksSearchNav")
            bl.addWidget(b)

        rl.addWidget(bar, 1)
        self._search_bar = bar
        self._search_row = row
        row.setFixedHeight(self._SEARCH_H0)
        self._set_search_nav_enabled(False)
        return row

    def _apply_search_theme(self):
        """검색줄 색 재적용.

        ⚠ 선택자를 **명시**한 규칙만 쓴다(`local_qss`가 필요한 선언 전용 문자열이
        아니다) — 선언만 주면 Qt가 `*{…}`로 감싸 하위 툴팁까지 덮는다.
        """
        pal = current_palette()
        self._search_input.setStyleSheet(
            f"QLineEdit#ksSearchInput {{ background: transparent; border: none; "
            f"padding: 0px; font-size: 14px; color: {pal['text']}; "
            f"selection-background-color: {pal['accent']}; "
            f"selection-color: {pal['accent_fg']}; }}")
        # 안내문은 고스트(흐린 회색) — 그라디언트는 테두리가 맡는다.
        self._search_input.set_hint_color(pal["text_muted"])
        self._search_count.setStyleSheet(
            f"QLabel#ksSearchCount {{ color: {pal['text_muted']}; background: transparent; "
            f"border: none; font-size: 12px; }}")
        # 전역 QSS의 QPushButton[variant="icon"](32×32 고정)를 이겨야 작아진다 —
        #   ⚠ setFixedSize가 아니라 **min/max를 QSS로** 다시 선언해야 한다.
        s = self._SEARCH_BTN
        self._search_bar.setStyleSheet(
            f"QPushButton#ksSearchNav {{ background: {pal['surface_alt']}; "
            f"color: {pal['text_sub']}; border: none; border-radius: {s // 2}px; "
            f"min-width: {s}px; max-width: {s}px; min-height: {s}px; max-height: {s}px; "
            f"padding: 0px; }}"
            f"QPushButton#ksSearchNav:hover {{ background: {pal['surface_hover']}; }}"
            f"QPushButton#ksSearchNav:disabled {{ background: transparent; }}")
        f = self._search_input.font()
        f.setPixelSize(14)               # QSS font-size는 fontMetrics에 반영되지 않는다
        self._search_input.setFont(f)
        self._search_bar.update()        # 타원 안쪽 채움색은 paintEvent가 팔레트에서 읽는다

    def _show_chips(self, on: bool):
        """집계 칩 표출 토글 — '표기 일관성 제안' 단계는 이 칩과 무관해 숨긴다.

        ⚠ 칩이 사라지면 교정 제안 쪽 구분선이 그만큼 올라가므로 검색줄도 다시
        맞춰야 한다. 칩 표출을 바꾸는 유일한 통로로 두는 이유가 그것.
        """
        self._chips_box.setVisible(on)
        QTimer.singleShot(0, self._align_search_row)

    def _set_search_nav_enabled(self, on: bool):
        for b in (self._search_prev_btn, self._search_next_btn):
            b.setEnabled(on)

    def _align_search_row(self, _pass: int = 0):
        """검색줄 높이를 조절해 원문·교정문의 구분선을 교정 제안의 구분선과 같은 높이로.

        고정 상수로 못 박지 않는 이유: 교정 제안 쪽 구분선 높이는 헤더 글꼴·집계 칩
        줄 수·DPI에 따라 달라진다. 그래서 **두 구분선의 실제 y를 재서** 그 차이만큼
        검색줄을 늘리고 줄인다. 검색줄 높이는 원문 칸만 밀어 내리고 카드 칸에는
        영향이 없으므로 한 번에 수렴하지만, Qt 레이아웃이 여러 패스에 걸쳐 확정되는
        경우가 있어(새 카드 pos()와 같은 이유) 안정될 때까지 몇 번만 다시 잰다.
        """
        row = getattr(self, "_search_row", None)
        src, sec = getattr(self, "_src_divider", None), getattr(self, "_sec_divider", None)
        if row is None or src is None or sec is None or not src.isVisible():
            return
        delta = sec.mapTo(self, QPoint(0, 0)).y() - src.mapTo(self, QPoint(0, 0)).y()
        if delta == 0 or _pass >= 4:
            return
        h = max(self._SEARCH_MIN_H, row.height() + delta)
        if h == row.height():
            return
        row.setFixedHeight(h)
        QTimer.singleShot(0, lambda: self._align_search_row(_pass + 1))

    # ── 검색 실행 ─────────────────────────────────
    def eventFilter(self, obj, ev):
        if (obj is getattr(self, "_search_input", None)
                and ev.type() == QEvent.Type.KeyPress):
            if ev.key() == Qt.Key_Escape:
                self._clear_search()
                return True
            if (ev.key() in (Qt.Key_Return, Qt.Key_Enter)
                    and ev.modifiers() & Qt.ShiftModifier):
                self._search_step(-1)    # Shift+Enter = 이전(returnPressed는 다음)
                return True
        return super().eventFilter(obj, ev)

    def _on_search_text(self, text: str):
        # ⚠ 공백을 **떼지 않는다** — 띄어쓰기 교정 도구라 '전후 ' 처럼 공백이 붙은
        #   질의가 의미를 갖는다. 공백뿐인 입력만 '질의 없음'으로 본다.
        self._search_query = text if text.strip() else ""
        if not self._search_query:
            self._search_timer.stop()
            self._run_search()           # 즉시 지운다(형광펜이 남아 있으면 안 된다)
            return
        self._search_timer.start(self._SEARCH_DEBOUNCE_MS)

    def _find_hits(self, view, q: str) -> list[tuple[int, int]]:
        """뷰의 **문서 좌표**로 된 검색 결과 목록(대소문자 무시).

        `_full_text` 오프셋이 아니라 문서 좌표인 이유: 렌더는 각주 표지 같은 글자를
        끼워 넣고, 교정문은 수락한 교정만큼 글자가 달라져 두 문서의 좌표가 서로도
        원문 오프셋과도 어긋난다. 각 문서에서 직접 찾으면 그 어긋남을 계산할 필요가
        없다.
        """
        if not q:
            return []
        doc = view.document()
        out, cur = [], QTextCursor(doc)
        while len(out) < self._SEARCH_MAX_HITS:
            cur = doc.find(q, cur, QTextDocument.FindFlag(0))
            if cur.isNull():
                break
            out.append((cur.selectionStart(), cur.selectionEnd()))
        return out

    # 형광펜 — 노란 형광펜 잉크. **테마와 무관하게 같은 값**을 쓴다(툴팁 칩·
    #   LightConfirmDialog와 같은 '테마 무관 표면' 관용구): 형광펜은 종이에 그은
    #   잉크라는 은유라 다크에서 색이 바뀌면 형광펜으로 안 읽힌다. 글자는 두 테마
    #   모두 어두운 색으로 덮어써야 노랑 위에서 읽힌다.
    _HL_BASE = "#FFF34D"     # 모든 결과
    _HL_ACTIVE = "#FFD11A"   # 지금 보고 있는 결과(한 단계 진한 노랑)
    _HL_FG = "#1A1D23"

    @classmethod
    def _search_colors(cls) -> tuple[str, str, str]:
        """(형광펜 배경, 활성 배경, 글자색)."""
        return cls._HL_BASE, cls._HL_ACTIVE, cls._HL_FG

    def _paint_search(self):
        """형광펜 표시 — 문서를 다시 그리지 않고 ExtraSelection으로 얹는다.

        ⚠ HTML에 섞어 넣으면 ↑/↓ 한 번마다 setHtml이 다시 돌아 수백 ms가 든다
        (미리보기 재렌더 비용의 96%가 setHtml). ExtraSelection은 문서를 건드리지
        않으므로 이동은 즉시다. ⚠ 대신 setHtml이 이걸 지우므로 _refresh_preview
        끝에서 반드시 다시 칠해야 한다.
        """
        base, active, fg = self._search_colors()
        src_pos = self._current_hit_pos()
        prv_pos = self._paired_prv_pos(src_pos)
        for key, view, act in (("src", self._source_view, src_pos),
                               ("prv", self._preview, prv_pos)):
            sels = []
            for s, e in self._search_hits.get(key, []):
                sel = QTextEdit.ExtraSelection()
                cur = QTextCursor(view.document())
                cur.setPosition(s)
                cur.setPosition(e, QTextCursor.KeepAnchor)
                sel.cursor = cur
                fmt = QTextCharFormat()
                fmt.setBackground(QColor(active if s == act else base))
                fmt.setForeground(QColor(fg))
                sel.format = fmt
                sels.append(sel)
            view.setExtraSelections(sels)

    def _current_hit_pos(self):
        hits = self._search_hits.get("src", [])
        if 0 <= self._search_idx < len(hits):
            return hits[self._search_idx][0]
        return None

    def _paired_prv_pos(self, src_pos):
        """원문 결과 하나에 대응하는 **교정문 결과의 문서 위치**(없으면 None).

        k번째끼리 짝짓지 않고 **위치가 가장 가까운 결과**를 고른다 — 수락한 교정이
        검색어를 바꾸면 두 문서의 결과 개수가 달라져, 인덱스로 짝지으면 어긋난
        지점 뒤가 통째로 밀린다(이 저장소가 정오표 '쪽 재정렬'에서 이미 겪은 부류).
        두 문서의 좌표 차이는 수락된 교정의 길이 차만큼뿐이라 결과 간격보다 훨씬
        작으므로, 가장 가까운 것이 곧 대응하는 것이다.
        ⚠ 형광펜(_paint_search)과 스크롤(_goto_search)이 **같은 규칙**을 써야 한다 —
        따로 정하면 활성 표시와 실제로 맞춰진 자리가 어긋난다.
        """
        prv = self._search_hits.get("prv", [])
        if src_pos is None or not prv:
            return None
        return min(prv, key=lambda h: abs(h[0] - src_pos))[0]

    def _run_search(self, keep_index: bool = False):
        """질의를 두 문서에서 다시 찾아 형광펜을 갱신한다(keep_index=현재 위치 유지)."""
        q = self._search_query
        old = self._search_idx
        self._search_hits = {"src": self._find_hits(self._source_view, q),
                             "prv": self._find_hits(self._preview, q)}
        n = len(self._search_hits["src"])
        if not n:
            self._search_idx = -1
        elif keep_index:
            self._search_idx = min(max(old, 0), n - 1)
        else:
            self._search_idx = 0
        self._paint_search()
        self._update_search_ui()
        if n and not keep_index:
            self._goto_search(self._search_idx)

    def _update_search_ui(self):
        hits = self._search_hits.get("src", [])
        if not self._search_query:
            self._search_count.setText("")
        elif not hits:
            self._search_count.setText("결과 없음")
        else:
            self._search_count.setText(f"{len(hits)}개의 결과 중 {self._search_idx + 1}번째")
        self._set_search_nav_enabled(len(hits) > 1)

    def _search_step(self, delta: int):
        hits = self._search_hits.get("src", [])
        if not hits:
            return
        self._search_idx = (self._search_idx + delta) % len(hits)
        self._paint_search()
        self._update_search_ui()
        self._goto_search(self._search_idx)

    def _goto_search(self, idx: int):
        """찾은 낱말이 **맨 위**에 오도록 원문·교정문을 함께 스크롤.

        교정문 쪽 대응 자리는 `_paired_prv_pos`가 정한다(형광펜과 같은 규칙).
        대응 결과가 아예 없으면 원문이 움직인 만큼만 교정문을 밀어 흐름을 지킨다.
        """
        src_hits = self._search_hits.get("src", [])
        if not (0 <= idx < len(src_hits)):
            return
        sync = getattr(self, "_scroll_sync", None)
        if sync:
            sync.suspend()          # 두 뷰를 각자 정확한 자리로 — 델타 전파를 잠시 끈다
        pos = src_hits[idx][0]
        moved = self._scroll_view_to(self._source_view, pos)
        near = self._paired_prv_pos(pos)
        if near is not None:
            self._scroll_view_to(self._preview, near)
        else:
            sb = self._preview.verticalScrollBar()
            sb.setValue(sb.value() + moved)   # 대응 결과 없음 — 흐름만 따라가게
        if sync:
            sync.resume()

    def _scroll_view_to(self, view, pos: int) -> int:
        """문서 위치 pos가 뷰포트 맨 위에 오게 스크롤 — 실제 이동량(px)을 돌려준다."""
        cur = QTextCursor(view.document())
        cur.setPosition(pos)
        sb = view.verticalScrollBar()
        before = sb.value()
        sb.setValue(before + view.cursorRect(cur).top() - self._SEARCH_TOP_PAD)
        return sb.value() - before

    def _clear_search(self):
        self._search_timer.stop()
        self._search_input.clear()      # textChanged → _on_search_text → _run_search
        self._search_input.setFocus()

    def _equalize_splitter(self):
        """세 칸을 균등 폭으로 되돌린다 — 원문·교정문 두 칸은 **정확히 같은 폭**.

        ⚠ 나눌 폭은 `width()`가 아니라 거기서 **핸들 폭을 뺀 값**이다(핸들 16px가
        바깥·안쪽 하나씩 = 32px). 빼지 않고 `w//3`을 넘기면 요청 합이 가용폭보다
        커져 Qt가 알아서 줄이는데, 그 배분이 균등하지 않아 실측 `[439, 440, 441]`처럼
        칸마다 1px씩 어긋났다. 미리보기는 같은 글을 좌우로 대조하는 화면이라 그
        1px이 경계에 걸린 줄의 줄바꿈 위치를 바꿔, 원문에서만 한 낱말이 다음 줄로
        넘어간다(사용자 보고 2026-08-12 — 'Fax. +82-2-748-7588').
        ⚠ 나머지 픽셀은 **카드 칸**에 몰아 준다. 앞의 두 칸에 나눠 주면 다시
        원문≠교정문이 되고, 그게 이 버그다. 안쪽 스플리터에 정확히 `2*share`만
        내주는 것도 같은 이유 — 홀수 폭이 남으면 Qt가 한 칸에만 1px을 얹는다.
        """
        outer = getattr(self, "_splitter", None)
        inner = getattr(self, "_inner_splitter", None)
        if outer is None or inner is None:
            return
        ihw = inner.handleWidth()
        avail = max(outer.width() - outer.handleWidth() - ihw, 3)
        share = avail // 3
        sizes = [2 * share + ihw, avail - 2 * share]
        if outer.sizes() != sizes:
            outer.blockSignals(True)
            outer.setSizes(sizes)
            outer.blockSignals(False)
        if inner.sizes() != [share, share]:
            inner.blockSignals(True)
            inner.setSizes([share, share])
            inner.blockSignals(False)

    def _build_source_panel(self) -> QWidget:
        panel = QFrame()
        panel.setProperty("role", "section")
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(24, 22, 24, 22)
        lay.setSpacing(0)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 14)
        hdr.addWidget(sub_label("원문"))
        hdr.addStretch()
        lay.addLayout(hdr)
        # 검색줄 높이 정렬의 기준선(_align_search_row) — 참조를 남긴다.
        self._src_divider = divider()
        lay.addWidget(self._src_divider)
        lay.addSpacing(14)

        self._source_view = QTextBrowser()
        self._source_view.setOpenExternalLinks(False)
        # ⚠ setOpenLinks(False)가 없으면 QTextBrowser가 anchorClicked 뒤에 **스스로**
        #   setSource("cid:N")을 호출한다 — 그런 리소스는 없으니 문서는 그대로지만
        #   프래그먼트 없는 URL이라 스크롤을 0으로 되돌려, 본문 하이라이트를 클릭한
        #   쪽만 맨 위로 튀었다(사용자 보고 2026-07-30 — 카드 클릭은 이 경로를 타지
        #   않아 정상이었다). 링크 처리는 _on_text_clicked가 전담한다.
        self._source_view.setOpenLinks(False)
        self._source_view.setFrameShape(QFrame.NoFrame)
        self._source_view.setStyleSheet("background: transparent; border: none;")
        self._source_view.anchorClicked.connect(self._on_text_clicked)
        
        from ui.widgets.components import SmoothScrollFilter
        self._source_smooth = SmoothScrollFilter(self._source_view.verticalScrollBar(), self)
        self._source_view.viewport().installEventFilter(self._source_smooth)
        
        # 스크롤 동기화 설정은 _build_preview_panel 이후에 연결
        lay.addWidget(self._source_view, 1)
        return panel

    def _build_preview_panel(self) -> QWidget:
        panel = QFrame()
        panel.setProperty("role", "section")
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(24, 22, 24, 22)
        lay.setSpacing(0)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 14)
        hdr.addWidget(sub_label("교정문"))
        hdr.addStretch()
        lay.addLayout(hdr)
        lay.addWidget(divider())
        lay.addSpacing(14)

        self._preview = QTextBrowser()
        self._preview.setOpenExternalLinks(False)
        self._preview.setOpenLinks(False)   # 원문 뷰와 동일 — 이유는 _build_source_panel 주석
        self._preview.setFrameShape(QFrame.NoFrame)
        self._preview.setStyleSheet("background: transparent; border: none;")
        self._preview.anchorClicked.connect(self._on_text_clicked)
        
        from ui.widgets.components import SmoothScrollFilter
        self._preview_smooth = SmoothScrollFilter(self._preview.verticalScrollBar(), self)
        self._preview.viewport().installEventFilter(self._preview_smooth)
        
        lay.addWidget(self._preview, 1)
        
        # 스크롤 동기화 (상대적 델타 동기화)
        self._scroll_sync = DeltaScrollSync(self._source_view.verticalScrollBar(), self._preview.verticalScrollBar())
        return panel

    def _build_card_panel(self) -> QWidget:
        self._inner_card = QFrame()
        
        lay = QVBoxLayout(self._inner_card)
        lay.setContentsMargins(6, 0, 6, 12)
        lay.setSpacing(0)

        # 헤더
        bar = QHBoxLayout()
        bar.setContentsMargins(10, 14, 10, 10)
        bar.setSpacing(8)
        title_row = QHBoxLayout()
        title_row.setSpacing(7)
        _icon = QLabel("✦")
        _icon.setStyleSheet("font-size: 14px; color: #7B5CFF; background: transparent;")
        title_row.addWidget(_icon)
        # '표기 일관성 제안' 단계에서 같은 자리를 다른 제목으로 쓴다(_set_grid_title).
        self._grid_title = _GradientTextLabel(
            "교정 제안",
            stops=[(0.0, "#A88BFF"), (0.5, "#5BB3FF"), (1.0, "#3DD9D6")],
        )
        title_row.addWidget(self._grid_title)
        bar.addLayout(title_row)
        bar.addStretch()
        bar_w = QFrame()
        bar_w.setLayout(bar)
        bar_w.setProperty("role", "header")
        lay.addWidget(bar_w)

        # 집계 칩 2행 — 1행: 전체/미적용/검수 필요(필터), 2행: 적용/거절/직접수정(상태).
        self._chips_box = QWidget()
        chips_v = QVBoxLayout(self._chips_box)
        chips_v.setContentsMargins(12, 2, 12, 0)
        chips_v.setSpacing(13)   # 두 행 사이 간격을 넉넉히
        # 칩 묶음의 자연 너비가 카드 컬럼의 최소 너비를 키워 3단 1:1:1을 깨뜨린다
        #   (기본 창 크기에서 카드 칸만 넓어짐). 너비 제약을 풀어 칸이 1/3로 줄 수 있게 한다.
        #   카테고리 칩은 FlowLayout으로 폭이 모자라면 다음 줄로 넘겨 글자가 잘리지 않게 한다.
        chips_v.setSizeConstraint(QLayout.SetNoConstraint)
        self._chips_box.setMinimumWidth(0)
        box_sp = QSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        box_sp.setHeightForWidth(True)   # 카테고리 줄바꿈에 따라 높이가 늘게
        self._chips_box.setSizePolicy(box_sp)

        # 1행: 전체·미적용·검수 필요(필터) — 1:1:1 균등 폭으로 가로 꽉 채움.
        self._title_chips_lay = QHBoxLayout()
        self._title_chips_lay.setSpacing(6)

        # 2행: 상태 칩(적용/거절/직접수정) — 1:1:1 균등 폭으로 가로 꽉 채움.
        self._status_row_lay = QHBoxLayout()
        self._status_row_lay.setSpacing(6)

        # (예비) 카테고리 필터 줄 — 현재는 검수 필요가 1행으로 이동해 비어 있음.
        self._cat_row_w = QWidget()
        self._cat_flow = FlowLayout(self._cat_row_w, hspacing=6, vspacing=6)
        cat_sp = QSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        cat_sp.setHeightForWidth(True)
        self._cat_row_w.setSizePolicy(cat_sp)

        chips_v.addLayout(self._title_chips_lay)
        chips_v.addLayout(self._status_row_lay)
        chips_v.addWidget(self._cat_row_w)
        lay.addWidget(self._chips_box)

        # 칩 섹션 ↔ 카드 목록 구분선 — 위아래 여백을 2.5배(8→20)로 넉넉히.
        #   role="divider" 글로벌 QSS는 _inner_card의 로컬 'background:surface' 캐스케이드에
        #   덮여 안 보였다 → 카드 내부 구분선과 동일하게 로컬 스타일시트로 직접 칠한다.
        div_wrap = QWidget()
        dwl = QVBoxLayout(div_wrap)
        dwl.setContentsMargins(12, 20, 12, 20)
        dwl.setSpacing(0)
        self._sec_divider = QFrame()
        self._sec_divider.setFixedHeight(1)
        self._sec_divider.setStyleSheet(
            f"background: {current_palette()['border']}; border: none;")
        dwl.addWidget(self._sec_divider)
        lay.addWidget(div_wrap)

        self._active_filter = None   # None=전체, PENDING_FILTER=미적용, 그 외=카테고리

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        # 카드 텍스트는 전부 세로 줄바꿈(원본=ZWSP 라벨, 교정=GrowingTextEdit)으로
        #   처리하므로 가로 스크롤은 항상 끈다 — 기본 창 크기에서 카드가 잘리며
        #   가로 스크롤바가 생기던 문제의 마지막 안전망.
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; } QWidget#ScrollContent { background: transparent; }")
        scroll.viewport().setAutoFillBackground(False)
        self._card_scroll = scroll
        self._new_scroll_content()
        self._loaded_card_count = 0
        scroll.verticalScrollBar().valueChanged.connect(self._on_scroll)

        # 유휴 프리페치 타이머 — 사용자가 조작하지 않는 틈에 카드를 조금씩 미리 만든다.
        self._prefetch_timer = QTimer(self)
        self._prefetch_timer.setInterval(self._IDLE_TICK_MS)
        self._prefetch_timer.timeout.connect(self._prefetch_tick)
        self._last_interaction = 0.0

        from ui.widgets.components import SmoothScrollFilter
        self._card_smooth = SmoothScrollFilter(scroll.verticalScrollBar(), self)
        scroll.viewport().installEventFilter(self._card_smooth)
        
        lay.addWidget(scroll, 1)
        
        wrap = AnimatedGradientBorder(self._inner_card, border_width=2, radius=14)
        wrap.set_animating(False)
        return wrap

    def _new_scroll_content(self):
        """카드 목록을 담을 새 콘텐츠 위젯으로 교체 — 옛 위젯은 QScrollArea가 파괴한다.

        카드를 한 장씩 `setParent(None)`으로 떼면 200장에 309ms가 든다(장당 1.5ms —
        위젯이 잠시 최상위 창이 되며 유령 창 위험까지 있는 그 경로). 콘텐츠를 통째로
        갈아끼우면 자식 트리가 C++에서 한 번에 파괴돼 64ms로 끝난다(실측 5배).
        ⚠ 교체 직후 옛 카드 위젯은 즉시 무효 — 호출자는 self._cards를 반드시 비울 것.
        """
        self._scroll_content = QWidget()
        self._scroll_content.setObjectName("ScrollContent")
        self._scroll_layout = QVBoxLayout(self._scroll_content)
        self._scroll_layout.setSpacing(9)
        self._scroll_layout.setContentsMargins(14, 12, 14, 14)
        self._scroll_layout.addStretch()
        self._card_scroll.setWidget(self._scroll_content)

    # ── 토스트 ───────────────────────────────────
    #   ★**자리 3칸(상·중·하)을 차례로 돈다**(사용자 지시 2026-10-19). 예전엔 토스트가 하나뿐이고
    #   늘 앱 정중앙에 떠서, 연달아 두 개가 나오면 앞의 것이 시간이 다 되기 전에 덮여 읽을 수 없었다
    #   (일관성 카드의 수락 확인 팝업을 토스트로 바꾸면서 연달아 뜨는 일이 잦아졌다).
    #   n번째 토스트는 n mod 3 자리에 뜨고 각자 제 타이머로 사라진다 — 네 번째는 첫 자리를 다시 쓴다.
    _TOAST_SLOTS = 3
    _TOAST_MS = 4500

    def _build_toast(self):
        """확인 팝업(LightConfirmDialog)과 같은 라이트 고정 카드 표면 — 헤드타이틀 +
        구분선 + 본문. 버튼만 없다(자동 소멸). 테마와 무관하므로 refresh_theme 불필요."""
        self._toasts = []
        for _i in range(self._TOAST_SLOTS):
            # 바깥 컨테이너는 그림자 여백만 담당(투명) — 그림자는 안쪽 box에 걸린다.
            w = QWidget(self)
            w.setObjectName("lcdToastWrap")
            # 앱 가운데 띠에 뜨므로 아래 콘텐츠 클릭을 가로채지 않게 마우스 통과(표시 전용).
            w.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            wrap = QVBoxLayout(w)
            wrap.setContentsMargins(20, 20, 20, 20)
            wrap.setSpacing(0)
            box, title_lbl, msg_lbl = build_light_card("", "")
            wrap.addWidget(box)
            # ⚠ 배경 없는 plain QWidget은 전역 QSS에 물들 수 있어 명시적으로 투명 고정.
            w.setStyleSheet(
                "QWidget#lcdToastWrap { background: transparent; border: none; }"
                + LIGHT_CARD_QSS)
            w.setVisible(False)
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda w=w: w.setVisible(False))
            self._toasts.append((w, title_lbl, msg_lbl, timer))
        self._toast_next = 0

    def _toast(self, message: str, title: str = "반복 일괄 처리"):
        # 패널이 아닌 '앱 창' 기준으로 표출 — 표시 시점에 최상위 창으로 옮겨
        #   사이드바/활동 패널에 의해 중심이 치우치지 않게 한다. (__init__ 시점엔
        #   아직 창에 안 붙어 있어 여기서 지연 reparent.)
        slot = self._toast_next
        self._toast_next = (slot + 1) % self._TOAST_SLOTS
        w, title_lbl, msg_lbl, timer = self._toasts[slot]
        win = self.window() or self
        if w.parentWidget() is not win:
            w.setParent(win)
        title_lbl.setText(title)
        msg_lbl.setText(message)
        set_card_msg_width(msg_lbl, message)
        w.adjustSize()
        # 좁은 창에서 가로로 넘치지 않게 — 래퍼(20×2)+카드(22×2) 여백을 뺀 폭으로 제한.
        avail = max(200, win.width() - 40)
        if w.width() > avail:
            msg_lbl.setMaximumWidth(max(140, avail - 84))
            w.adjustSize()
        w.setVisible(True)
        w.raise_()
        self._position_toasts()
        timer.start(self._TOAST_MS)

    def _position_toasts(self):
        """보이는 토스트를 상·중·하 자리에 놓는다. 칸 간격은 보이는 것 중 가장 큰 높이 —
        내용 길이가 달라도 서로 겹치지 않는다(래퍼의 투명 여백 20px이 그 사이 간격이 된다)."""
        shown = [(i, t[0]) for i, t in enumerate(self._toasts) if t[0].isVisible()]
        if not shown:
            return
        pitch = max(w.height() for _i, w in shown) - 12
        for i, w in shown:
            host = w.parentWidget() or self
            tw, th = w.width(), w.height()
            x = (host.width() - tw) // 2
            y = (host.height() - th) // 2 + (i - 1) * pitch
            y = min(max(12, y), max(12, host.height() - th - 12))
            w.move(max(12, x), y)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._equalize_splitter()
        self._align_search_row()
        self._position_toasts()

    def showEvent(self, e):
        # 스테이지 전환으로 처음 보일 때는 크기가 그대로라 resizeEvent가 안 온다 —
        #   구분선 y는 보이기 전엔 0이므로 이때 한 번 더 맞춘다.
        super().showEvent(e)
        QTimer.singleShot(0, self._align_search_row)

    def _on_scroll(self, value):
        self._note_interaction()
        if self._fam_mode:
            return          # 가족 카드는 전량 즉시 생성 — 점진 로딩 대상이 아니다
        sb = self._card_scroll.verticalScrollBar()
        # 바닥에 닿기 전(80%)에 미리 보충 — 프리페치가 못 따라온 경우의 안전망.
        if sb.maximum() > 0 and value >= sb.maximum() * 0.8:
            self._load_more_cards(self._SCROLL_CHUNK)
        else:
            # 여유분이 줄었으면 유휴 프리페치를 다시 깨운다(버퍼가 차면 스스로 잔다).
            self._schedule_prefetch()

    # ── 유휴 프리페치 ─────────────────────────────
    def _note_interaction(self):
        """사용자 조작 시각 기록 — 조작 중에는 프리페치를 쉬게 해 끊김을 없앤다."""
        self._last_interaction = time.monotonic()

    def _schedule_prefetch(self):
        """남은 카드가 있으면 유휴 프리페치 시작, 다 만들었으면 정지."""
        if not hasattr(self, "_prefetch_timer"):
            return
        if self._loaded_card_count < len(self._occ):
            if not self._prefetch_timer.isActive():
                self._prefetch_timer.start()
        else:
            self._prefetch_timer.stop()

    def _prefetch_tick(self):
        if self._fam_mode:
            self._prefetch_timer.stop()
            return
        if self._loaded_card_count >= len(self._occ):
            self._prefetch_timer.stop()
            return
        # 방금 스크롤·클릭이 있었으면 이번 틱은 건너뛴다(타이머는 계속 돈다).
        if (time.monotonic() - self._last_interaction) * 1000 < self._IDLE_QUIET_MS:
            return
        # 이미 화면 아래로 충분한 여유분이 쌓여 있으면 쉰다 — 카드를 무한정 미리
        #   만들지 않는다. 삽입 비용은 **이미 만들어 둔 카드 수에 비례**해 커지므로
        #   (150장 상태에서 1장 삽입도 ~77ms) 목록을 짧게 유지하는 게 곧 반응성이다.
        #   사용자가 내려오면 _on_scroll이 다시 깨운다.
        sb = self._card_scroll.verticalScrollBar()
        if sb.maximum() - sb.value() > self._PREFETCH_AHEAD * self._card_scroll.viewport().height():
            self._prefetch_timer.stop()
            return
        self._load_more_cards(self._IDLE_CHUNK)

    # ══════════════════════════════════════════════
    # 공개 API
    # ══════════════════════════════════════════════
    def load(self, corrections, options, file_name="", full_text="",
             footnote_lines=None, tables=None):
        self._reset_document(options, full_text, footnote_lines, tables)
        self._corrections = self._sort_by_position(corrections)
        self._build_occurrences()
        self._show_document()

    def _reset_document(self, options, full_text, footnote_lines, tables=None):
        """새 문서를 받기 전 문서 단위 상태를 비운다(load·restore_state 공용)."""
        self._full_text = full_text or ""
        # 표 배치(core/hwp_tables.table_layout) — 미리보기가 표 구간을 셀 격자로 그린다. **표시 전용**:
        #   본문·오프셋·등장은 그대로다. 본문 밖·겹침·순서가 어긋난 배치는 버린다(그 표는 줄 글로).
        self._tables = self._valid_tables(tables, len(self._full_text))
        # 각주에서 실려 온 줄의 **문자 오프셋 구간**. HWP 추출은 각주 텍스트를 본문 문장
        #   한가운데에 실어 오므로(…'TLS 1.3' / [각주] / '을 적용해…'), 표시를 구분하지
        #   않으면 사용자가 각주를 문장의 일부로 읽는다(사용자 보고 2026-07-30).
        #   ⚠ 추출 텍스트·오프셋은 그대로 두고 **표시만** 구분한다 — 재배열하면 등장
        #   인덱스가 브리지 RepeatFind 순서와 어긋난다.
        #   ⚠ `footnote_lines`에는 **실제 각주만** 넣을 것(워커의 `note_lines`는 글상자·
        #   표·목차까지 포함하는 다른 목록이다 — 그걸 넘기면 표지가 온 문서에 붙는다).
        self._note_ranges = self._note_ranges_from_lines(footnote_lines)
        self._options = options
        self._active_filter = None        # 새 문서 — 카테고리 필터 초기화
        self._active_occ_id = None
        self._flip_cache.clear()          # 본문이 바뀌었다 — 등장 수 캐시 무효
        # 이음매 그룹 캐시는 교정 목록 **길이**로만 무효화된다(_junction_members) — 새 문서의
        #   교정 수가 우연히 같으면 이전 문서의 교정 dict를 그룹으로 돌려준다.
        self._jmap_n = -1
        # 표기 일관성 단계 도중에 초기화하고 새 문서를 받으면 그리드가 계열 카드 모드로 남는다.
        if self._fam_mode:
            self._fam_mode = False
            self._families, self._fam_all, self._fam_cards = [], [], []
            self._set_grid_title("교정 제안", self._CARD_STOPS)
            self._show_chips(True)
        self._fam_round = 0               # 새 문서 — 표기 일관성 회차·결정 기록 초기화
        self._fam_word_choices, self._fam_decided = {}, {}
        self._fam_words, self._word_cards = [], []
        self._fam_blocked, self._fam_broken = [], []
        self._fam_resume = None
        self._search_timer.stop()
        self._search_input.clear()        # 새 문서 — 이전 파일의 검색어는 무의미
        self._search_query = ""
        self._search_hits, self._search_idx = {}, -1
        self._update_search_ui()

    def _show_document(self):
        self._rebuild_cards()
        self._refresh_preview(keep_scroll=False)   # 새 문서는 맨 위에서 시작
        self._emit_counts()
        # 첫 표시 시 3단 1:1:1 강제(기본 창 크기에서도) + 검색줄 높이 정렬.
        QTimer.singleShot(0, self._equalize_splitter)
        QTimer.singleShot(0, self._align_search_row)

    # ── 검토 저장 · 이어서 하기 (core/review_session) ──────────
    _OCC_TRANSIENT = ("c", "uid")   # 복원 때 다시 잇는 참조·실행마다 새로 매기는 번호

    def export_state(self) -> dict:
        """검토 상태 스냅숏 — `restore_state`가 그대로 되살린다.

        ★등장(occurrence)을 **그대로** 내보낸다. 본문에서 다시 찾아 만들면 auto/by_user
          (반복 전파 규칙)·excluded/shadowed가 처음 상태로 돌아가 사용자의 부분 결정이
          사라진다(`_apply_unify`의 '전체 재구성 금지'와 같은 이유).
        ⚠ 교정 목록의 순서가 곧 등장의 `ci`다 — 복원은 다시 정렬하지 않는다.
        ⚠ 표기 일관성 단계 **도중**이면 그 단계에 들어가기 직전 상태를 내보낸다. 단계 안의
          결정은 '적용'을 눌러야 교정에 반영되므로 반쯤 고른 계열 카드는 저장하지 않는다.
        ⚠ 살아 있는 객체를 그대로 담아 돌려준다 — 호출부가 곧바로 직렬화할 것.
        """
        if self._fam_mode and self._fam_resume is not None:
            fam = self._fam_resume
        else:
            fam = {"round": self._fam_round, "decided": self._fam_decided,
                   "word_choices": self._fam_word_choices,
                   "blocked": self._fam_blocked, "broken": self._fam_broken}
        return {
            "corrections": self._corrections,
            "occ": [{k: v for k, v in o.items() if k not in self._OCC_TRANSIENT}
                    for o in self._occ],
            "fam": fam,
        }

    @staticmethod
    def _valid_tables(tables, n):
        out, last = [], 0
        for t in sorted(tables or [], key=lambda t: t.get("start", -1)):
            try:
                s, e, cells = t["start"], t["end"], t["cells"]
                if not (last <= s < e <= n) or not cells:
                    continue
                if cells[0]["start"] != s or cells[-1]["end"] != e or any(
                        a["end"] != b["start"] for a, b in zip(cells, cells[1:])):
                    continue                        # 칸 구간이 표를 빈틈없이 나누지 않는다
                if any(c["start"] > c["end"] for c in cells):
                    continue
                if any(c["r"] < 0 or c["c"] < 0 or c["rs"] < 1 or c["cs"] < 1
                       or c["r"] + c["rs"] > t["rows"] or c["c"] + c["cs"] > t["cols"]
                       for c in cells):
                    continue
            except (KeyError, TypeError):
                continue
            out.append(t)
            last = e
        return out

    def restore_state(self, state: dict, options, full_text="", footnote_lines=None,
                      tables=None):
        """`export_state` 스냅숏으로 검토 화면을 되살린다.

        스냅숏이 본문과 맞지 않으면 **패널을 건드리기 전에** ValueError를 낸다 — 틀린 자리에
        결정을 얹느니 저장본을 버리고 새로 분석하는 편이 낫다(호출부가 안내한다).
        """
        text = full_text or ""
        cors = list(state.get("corrections") or [])
        occs = []
        for raw in state.get("occ") or []:
            ci = raw.get("ci")
            if not isinstance(ci, int) or not 0 <= ci < len(cors):
                raise ValueError("등장의 교정 번호가 목록 밖입니다")
            o = dict(raw)
            p = o.get("pos")
            orig = cors[ci].get("original", "")
            if p is not None and text[p:p + len(orig)] != orig:
                raise ValueError("등장 위치가 본문과 맞지 않습니다")
            o["c"] = cors[ci]
            occs.append(o)
        if cors and not occs:
            raise ValueError("등장 목록이 비어 있습니다")

        self._reset_document(options, text, footnote_lines, tables)
        self._corrections = cors
        self._occ = []
        for o in occs:
            o["uid"] = self._new_uid()
            self._occ.append(o)
        self._ov_pairs = None
        self._reindex_occ()
        fam = state.get("fam") or {}
        self._fam_round = int(fam.get("round") or 0)
        self._fam_decided = dict(fam.get("decided") or {})
        self._fam_word_choices = dict(fam.get("word_choices") or {})
        self._fam_blocked = list(fam.get("blocked") or [])
        self._fam_broken = list(fam.get("broken") or [])
        # 파생값(교정 상태·skip_occurrences·겹침 합성)은 등장 상태에서 다시 계산한다 —
        #   저장된 값과 같아야 정상이고, 계산식이 하나뿐이라 어긋날 길이 없다.
        self._derive_all()
        self._show_document()

    def get_corrections(self) -> list:
        return self._corrections

    def get_occurrence_rows(self) -> list:
        """등장(occurrence) 1곳 = 1행짜리 결정 목록 — 정오표가 등장 단위로 쓰인다.

        ⚠ `Correction.skip_occurrences`만으로는 등장별 진실을 복원할 수 없다. 거기엔
        **사용자가 거절한 등장**과 **애초에 등장이 아닌 자리**(`excluded` — '성장단계'
        카드가 '성장단계별'을 부분문자열로 잡은 경우, _mark_stem_boundary_skips 참조)가
        섞여 들어간다. 정오표에 후자를 '거절'로 적으면 사용자가 고르지도 않은 결정이
        문서로 남는다. 그래서 상태를 **여기서** 그대로 내보낸다.

        Returns:
            [{"ci": 교정 인덱스, "occ": 그 교정 안에서의 등장 인덱스(0-based, 문서 순
              = 브리지 RepeatFind 순 = skip_occurrences와 같은 좌표계),
              "status": "accepted"|"rejected"|"pending",
              "excluded": bool,   # 등장이 아님 → 정오표에서 제외할 것
              "shadowed": bool,   # 더 긴 교정에 가려짐 → 그쪽 행이 대표하므로 제외할 것
              "found": bool,      # 본문에서 위치를 못 찾은 합성 항목이면 False
              "pos": int|None, "end": int|None}, …]   # 추출 텍스트에서의 자리

        ★`pos`/`end`(추출 텍스트 기준 구간)를 함께 내보내는 이유는 **교정본 모드의
          등장 좌표계 보정** 때문이다. apply는 '긴 원문 우선'으로 치환하므로, 더 긴
          교정에 먹히는 등장은 그 교정이 적용되는 순간 **문서에서 사라진다**. 그러면
          남은 등장의 번호가 앞으로 밀려 `skip_occurrences`가 엉뚱한 자리를 가리킨다
          (실측 2026-08-08: '해야한다' 14곳 중 5곳이 '고려해야한다' 등에 먹혀 남은 9곳의
          번호가 밀렸고, 멀쩡한 2곳이 건너뛰어져 교정본에만 미반영으로 남았다).
          어느 등장이 사라지는지는 **구간 겹침**으로만 알 수 있어 위치가 필요하다
          (`ApplyWorker._plan_occurrences` 참조).
        """
        rows, seen = [], {}
        for o in self._occ:
            ci = o["ci"]
            k = seen.get(ci, 0)
            seen[ci] = k + 1
            rows.append({
                "ci":       ci,
                "occ":      k,
                "status":   o.get("status", "pending"),
                "excluded": bool(o.get("excluded")),
                "shadowed": bool(o.get("shadowed")),
                "found":    o.get("pos") is not None,
                "pos":      o.get("pos"),
                "end":      o.get("end"),
            })
        return rows

    def _sort_by_position(self, corrections):
        if not self._full_text:
            return list(corrections)
        text = self._full_text
        end = len(text) + 1

        def pos(c):
            orig = c.get("original", "")
            idx = text.find(orig) if orig else -1
            return idx if idx >= 0 else end
        return sorted(corrections, key=pos)

    # ── 등장 위치별 항목 구성 ─────────────────────
    def _build_occurrences(self):
        self._occ = []
        self._ov_pairs = None        # 등장이 새로 만들어진다 — 겹침 캐시 무효화
        text = self._full_text
        auto_apply = self._options.get("auto_apply", False)
        
        for ci, c in enumerate(self._corrections):
            if auto_apply:
                if c.get("status") == "rejected":
                    continue
                if c.get("source") == "dict_flag":
                    continue
                    
            orig = c.get("original", "")
            positions = []
            if text and orig:
                start = 0
                while True:
                    idx = text.find(orig, start)
                    if idx == -1:
                        break
                    positions.append(idx)
                    start = idx + len(orig)
            if not positions:
                positions = [None]   # 본문에서 못 찾음 → 합성 단일 항목
            total = len(positions)
            init = c.get("status", "pending")
            _ud_card = c.get("source") == USER_DICT_SOURCE
            for k, p in enumerate(positions):
                self._occ.append({
                    "uid": self._new_uid(),
                    "ci": ci, "c": c, "pos": p,
                    "end": (p + len(orig)) if p is not None else None,
                    "rep_index": k + 1, "rep_total": total,
                    "status": init, "shadowed": False,
                    # 반복 일괄 처리 플래그 — auto: 다른 반복 카드의 선택이 자동
                    #   전파된 상태, by_user: 사용자가 이 카드를 직접 선택(전파로
                    #   덮어쓰지 않음). _set_status 참조. 로드 시점에 상태가 이미
                    #   정해져 있으면(auto_apply 사전 결정 등) 일괄 처리로 취급해
                    #   반대 선택 시 확인 팝업을 거치게 한다.
                    # ⚠ 사용자 첨부 사전(user_dict) 카드는 예외다. 수락 상태로 뜨는 건
                    #   '반복 전파'가 아니라 사용자가 사전에 적어 둔 결정이라, auto로
                    #   두면 거절할 때마다 "반복 항목을 반대로 처리할까요?"라는 엉뚱한
                    #   팝업이 뜬다. 한 번 눌러 거절할 수 있어야 한다(사용자 지시
                    #   2026-09-03: "개별적으로 거절도 가능").
                    "auto": init != "pending" and not _ud_card, "by_user": False,
                })
        # 문서 등장 순으로 정렬(없는 항목은 끝)
        self._occ.sort(key=lambda o: (o["pos"] is None, o["pos"] or 0))
        self._reindex_occ()
        self._mark_stem_boundary_skips()
        self._resolve_overlaps()
        self._derive_all()

    def _mark_stem_boundary_skips(self):
        """순수 '분리' 띄어쓰기 교정('성장단계'→'성장 단계')은 결정론 다수결이 **어절
        base**(조사 제거) 기준으로 판정한 것이라, 원문 어절이 정확히 그 base일 때만
        적용해야 한다. 그러나 등장 탐색은 부분문자열이라 '성장단계별·성장단계론' 같은
        **더 긴 복합어**까지 잡아 반복 수(N)와 실제 치환을 근거 수치(13회)보다 부풀린다
        (사용자 보고: 근거 13회인데 반복 83). → 그런 복합어 등장을 excluded로 표시해
        카드/카운트/하이라이트에서 빼고(=shadowed) 적용에서 skip한다. 남는 등장은 어절
        base가 original과 정확히 일치하는 것(조사 변형 포함)뿐이라 근거 수치와 정합.

        dict_flag(검수 필요) 카드도 같은 필터를 받는다(2026-07-06) — 미등재어 토큰은 한글 런
        단위로 추출된 것이라 더 긴 낱말 속 조각('책임연'⊂'책임연구원으로')은 등장이 아니다.

        kiwi 미설치 시 strip_josa=None → 필터 미적용(현행 부분문자열 동작 유지·무회귀).

        ⚠ 판정은 (본문, 교정 내용, 등장 위치)에만 의존하고 그 셋은 검수 중 바뀌지 않으므로
        등장별로 1회만 계산한다(_stem_done). 역방향 교정 합류처럼 등장이 추가될 때 이
        함수를 다시 불러도 새 등장만 kiwi를 태운다 — 전수 재계산이면 등장 수천 개 문서에서
        클릭마다 수백 ms가 붙는다. 교정값 인라인 수정은 _on_corrected_edited가 무효화한다.
        """
        text = self._full_text
        if not text:
            return
        try:
            from core import morph as _morph
        except Exception:
            return
        if not _morph.available():
            return
        import re as _re
        _hang = _re.compile(r"[^가-힣]")
        # 인용 구간(남의 제목·참고문헌) — 일관성 카드는 그 속 등장을 바꾸지 않는다(core/citation_spans).
        #   워커 [7]·[9.2]가 같은 구간을 가린 텍스트로 다수결을 셌으므로 근거 수치와도 맞는다.
        from core import citation_spans as _cit
        if getattr(self, "_cit_text", None) is not text:
            self._cit_text, self._cit_spans = text, _cit.citation_spans(text)
        for o in self._occ:
            p = o.get("pos")
            if p is None or o.get("_stem_done"):
                continue
            o["_stem_done"] = True
            c = o["c"]
            orig = c.get("original", "") or ""
            corr = c.get("corrected", "") or ""
            if c.get("consistency_flip") and _cit.covers(self._cit_spans, p, p + len(orig)):
                o["excluded"] = True
                continue
            # 대상 ①: 순수 '분리' 띄어쓰기 교정(글자 불변 + 원문 공백 없음 + 공백 추가).
            is_split = not (" " in orig or not corr or orig == corr
                            or orig.replace(" ", "") != corr.replace(" ", "")
                            or corr.count(" ") <= orig.count(" "))
            # 대상 ②: dict_flag(검수 필요) 카드. 미등재어 토큰은 사전 스크리닝이 **한글 런**
            #   단위로 추출한 것이라, 더 긴 낱말 속 우연한 부분문자열은 같은 낱말이 아니다
            #   (사용자 보고 2026-07-06: '책임연'(표 안 저자 줄임) 카드가 본문 정상 표기
            #   '책임연구원으로' **속**을 반복 1/2로 하이라이트 — 교정란 편집·수락 시
            #   '책임연구원구원' 오염 경로. [R] 가드가 AI 확장 카드를 드롭하자 안전망 [6]의
            #   covered 억제가 풀려 dict 카드로 재발한 케이스). 조사형('키메세지를')은
            #   아래 base 비교가 같은 낱말로 인정하므로 계속 포함된다.
            is_flag = c.get("source") == "dict_flag" and orig and " " not in orig
            # 대상 ③: 자기확장 카드(2026-07-15 실측 '미생성'→'미생성 코드') — 순수 한글 원문이
            #   교정문(공백 제거)의 진부분문자열인 경우. AI 조사형 확장('미생성이'→'미생성 코드가')
            #   을 일관성 Case A가 bare 카드로 전파하면, 부분문자열 등장 탐색이 더 긴 복합어
            #   ('미생성코드', 524곳 대부분) 속 접두까지 잡아 수락 시 '미생성 코드코드' 중복 오염이
            #   생긴다. 확장 교정은 낱말이 홀로 선 등장(조사형 포함)에만 유효하므로 어절 base 정확
            #   일치만 남긴다(교정형을 이미 담은 어절 — '미생성코드' 속 '미생성' — 은 제외).
            #   부호 섞인 카드(punct 괄호 보충 등)는 한글-only 판정 밖이라 무영향.
            corr_ds = corr.replace(" ", "")
            is_expand = bool(
                orig and corr_ds != orig and orig in corr_ds
                and _re.fullmatch(r"[가-힣]+", orig)
                and _re.fullmatch(r"[가-힣]+", corr_ds)
            )
            # 대상 ④: 순수 '결합' 띄어쓰기 카드('적정 급여'→'적정급여', 워커 [7] 다수결 통일의
            #   붙임 방향) — 글자 불변·순수 한글 다어절 원문·공백 감소(2026-07-15 사용자 보고).
            #   근거 수치(morph.find_compound_spacing_consistency)는 어절 경계 pair(왼쪽
            #   (?<![가-힣]) + 오른쪽 조사 런)만 세는데, 등장 탐색은 부분문자열이라 '부적정
            #   급여'(왼쪽 다른 낱말)·'개선 방안연구'(오른쪽 다른 낱말)까지 잡아 반복 수가
            #   근거보다 부풀고('관리 체계' 1회↔반복 3), 수락 시 제3의 낱말 경계까지 바꾼다.
            #   아래 한글 런 base 비교가 양쪽 경계를 근거 수치와 같은 기준으로 판정한다
            #   (조사형 '적정 급여를'은 base 일치로 유지). 부호 섞인 결합 카드(punct ⑥
            #   '있다 (경향신문'→'있다(경향신문' 등)는 한글-only 판정 밖이라 무영향.
            is_join = bool(
                orig and corr and " " in orig
                and orig.replace(" ", "") == corr_ds
                and corr.count(" ") < orig.count(" ")
                and _re.fullmatch(r"[가-힣]+(?: [가-힣]+)+", orig)
            )
            # 대상 ⑤: 규범표기 카드([5.7] norm_map·[5.8] 어문 페어) — 원문이 문서의 **한글 런
            #   전체**로 조회된 것이라, 더 긴 런 속 우연한 부분문자열은 같은 낱말이 아니다.
            #   2026-08-03 사용자 보고에서 '말이'(→말니) 카드가 '말이에요' **속**을 반복 1/2로
            #   하이라이트했다 — 수락하면 '말니에요'가 된다. 글자를 바꾸는 교정이라 is_split·
            #   is_join(글자 불변)·is_flag(dict_flag)·is_expand(자기확장) 어디에도 안 걸렸다.
            #   ⚠ 여기선 base 비교가 아니라 **형태소 경계**로 판정한다(아래) — base 비교는
            #   '컨텐츠'(→콘텐츠)가 '컨텐츠산업' 속에서 발동하는 정당한 성분 교정까지 죽인다.
            is_norm = bool(
                c.get("source") == "dict" and c.get("category") == "규범표기"
                and orig and _re.fullmatch(r"[가-힣]+", orig)
            )
            if not (is_split or is_flag or is_expand or is_join or is_norm):
                continue
            orig_h = _hang.sub("", orig)
            if not orig_h:
                continue
            # 이 등장을 감싼 어절 추출 후 조사 제거 base 비교.
            #   ⚠ 어절 경계는 공백이 아니라 **한글 런**으로 잡는다(2026-07-03 치명 버그 수정).
            #   공백 경계 토큰은 붙은 문장부호를 포함해('언어스타일로,'·'물어봄으로써.')
            #   strip_josa가 조사를 못 떼 base 불일치 → 멀쩡한 조사형 등장이 excluded로
            #   오판정됐다. excluded는 카드에서 숨겨지고 적용에서 무조건 skip이라, 사용자가
            #   보지도 못한 채 **수락한 교정이 조용히 누락**됐다(고독사 hwpx 실측: '언어스타일'
            #   16곳 중 4곳('언어스타일로,') 등 8곳+ 무단 미치환 — 신뢰성 치명 보고).
            #   등장 양끝에서 한글만 이어붙이면 부호가 끼지 않아 strip_josa가 정상 동작한다.
            left = p
            while left > 0 and "가" <= text[left - 1] <= "힣":
                left -= 1
            right = p + len(orig)
            while right < len(text) and "가" <= text[right] <= "힣":
                right += 1
            token = text[left:right]
            token_h = _hang.sub("", token)
            # ⚠ 등장 어절 = 원문 그대로(조사 포함)면 무조건 포함. 원문 자체가 조사를 담은
            #   카드('…채널을'→'…채널 을 분리' 등)에서 조사를 떼고 비교하면 전부 불일치로
            #   제외돼 카드가 통째로 사라졌다(2026-07-02 미탐 보고 — 회귀 수정).
            if token_h == orig_h:
                continue
            if is_norm:
                # 규범표기(대상 ⑤) — 등장의 **양끝이 모두 형태소 경계**이고 그 런에
                #   용언·어미·계사가 없을 때만(=순수 체언 연쇄) 같은 낱말로 인정한다.
                #   유지: '컨텐츠'⊂'컨텐츠를'(컨텐츠+를)·'컨텐츠산업'(컨텐츠+산업).
                #   제외: '말이'⊂'말이에요'(말+이/VCP+에요/EF — 용언 꼬리),
                #        '말이'⊂'말이야기'(체언 연쇄지만 끝이 경계 아님).
                b = _morph.nominal_boundaries(token)
                if b is None or (p - left) not in b or (p + len(orig) - left) not in b:
                    o["excluded"] = True
                continue
            base = _morph.strip_josa(token) or token
            if _hang.sub("", base) != orig_h:       # 어절 base ≠ original → 더 긴 복합어 → 제외
                o["excluded"] = True

    def _resolve_overlaps(self):
        """겹치는 등장 해소 — '키메세지'(bare)가 '키메세지를' 안에서 부분문자열로
        매칭돼 같은 위치에 카드가 둘 뜨던 문제를 제거한다(가장 긴 매치가 승리).

        진 쪽은 shadowed=True로 표시 — 카드/카운트/하이라이트에서 빼고, 적용 시
        해당 등장은 skip해(긴 교정이 그 자리를 담당) 이중 치환을 막는다.
        등장 인덱스는 그대로 두므로(브리지 RepeatFind 부분문자열 순서와 정렬)
        부분 거절 skip 인덱스 정합성이 유지된다.
        """
        real = [o for o in self._occ if o["pos"] is not None]
        # 긴 span 우선, 같으면 앞 위치 우선
        real.sort(key=lambda o: (-(o["end"] - o["pos"]), o["pos"]))
        occupied = _Occupancy(len(self._full_text))
        for o in real:
            s, e = o["pos"], o["end"]
            # 어절 base 불일치로 제외된 등장(_mark_stem_boundary_skips) — 카드/카운트에서
            #   숨기되(shadowed) 자리를 점유하지 않는다(치환 안 하므로). 스킵은 excluded로 별도 처리.
            if o.get("excluded"):
                o["shadowed"] = True
                continue
            if occupied.hits(s, e):
                o["shadowed"] = True
            else:
                o["shadowed"] = False
                occupied.take(s, e)
        # 카드 표시용 반복 번호를 '보이는(=shadowed 아님)' 등장 기준으로 재계산
        from collections import defaultdict
        groups = defaultdict(list)
        for o in self._occ:
            if not o["shadowed"]:
                groups[o["ci"]].append(o)
        for occs in groups.values():
            occs.sort(key=lambda o: (o["pos"] is None, o["pos"] or 0))
            for k, o in enumerate(occs):
                o["rep_index"] = k + 1
                o["rep_total"] = len(occs)

    def _create_card(self, occ: dict, cid: int) -> QFrame:
        data = occ["c"]
        card = QFrame()
        card.setObjectName(f"card_{cid}")
        card.setProperty("occ_id", cid)
        card._occ = occ         # 반복 라벨 동기화 등 아래 헬퍼가 먼저 참조한다
        # 세로 Maximum(성장 금지) — 카드가 적어 목록에 여분 공간이 남으면 스크롤
        #   레이아웃이 카드를 세로로 부풀리고, 그 여분이 원본 라벨로 흘러 들어가
        #   빈 공간이 생겼다(실측 137px vs 정답 14px). 필요 높이(hfw)만큼만 차지.
        card.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        card.setCursor(Qt.PointingHandCursor)
        # 왼쪽 클릭만 카드로 이동한다 — 오른쪽 클릭은 '이 곳만' 메뉴(_card_menu)다. 메뉴가 뜬
        #   사이 카드가 맨 위로 미끄러져 가면 메뉴가 어느 카드를 가리키는지 헷갈린다.
        card.mousePressEvent = (
            lambda e, c=cid: self._scroll_to(c) if e.button() == Qt.LeftButton else None)
        cl = QVBoxLayout(card)
        cl.setSpacing(10)
        cl.setContentsMargins(14, 12, 14, 14)

        pal = current_palette()

        # 상단: 타이틀 + 수락/거절 버튼
        top = QHBoxLayout()
        top.setSpacing(6)
        # 카테고리 배지만 표출(source 라벨 'AI 오탈자/사전검증' 제거) — '왜 교정 제안했는지'.
        #   집계 칩과 동일한 _pill_qss로 라운드풀·색/글자색 통일. 검수 필요는 경고색.
        needs_review = _needs_review(data)
        cat = _display_category(data)
        cat_chip = label(cat)
        cat_chip.setStyleSheet(_pill_qss(pal, "review" if needs_review else "normal"))
        top.addWidget(cat_chip)
        # 반복 표시는 항상 만들어 두고 필요할 때만 보인다 — 등장이 나중에 늘거나(역방향
        #   교정 합류) 겹침 판정이 바뀌면 k/N이 달라지는데, 라벨이 없으면 카드를 새로
        #   만드는 수밖에 없다(=목록 전량 재생성). _sync_rep_label이 제자리 갱신한다.
        # ⚠ **여기서 setVisible(True)를 부르지 말 것.** `top`은 아직 어떤 위젯에도
        #   붙지 않은 레이아웃이라(아래 `cl.addLayout(top)`에서야 붙는다) addWidget을
        #   해도 라벨은 **부모가 없는 상태**다. 부모 없는 위젯을 show하면 Qt가 그것을
        #   **최상위 창으로 띄운다** — 카드마다 빈 팝업창이 하나씩 번쩍이는 원인이었다
        #   (실측: 카드 14장 → 유령 창 14개, 사용자 보고 2026-07-27). 그래서 처음부터
        #   올바른 텍스트로 만들고, 숨김만 지정한다(숨기기는 창을 만들지 않아 안전).
        rep_text = _rep_text(occ)
        rep_lbl = label(rep_text)
        rep_lbl.setStyleSheet(
            f"color: {pal['text_muted']}; font-size: 11px; border: none; background: transparent;")
        if not rep_text:
            rep_lbl.setVisible(False)   # 숨은 위젯은 레이아웃에서 빠진다(여백도 안 생김)
        top.addWidget(rep_lbl)
        card._rep_lbl = rep_lbl
        # '개별' 표지 — 이 등장은 '이 곳만'(Shift+클릭) 처리돼 다른 카드의 일괄 결정이
        #   바꾸지 않는다(_set_solo). 반복 라벨과 같은 이유로 처음부터 만들고 숨김만
        #   지정한다(부모 없는 위젯을 보이게 하면 최상위 창이 뜬다). 표시 전환은 _style_card.
        solo_lbl = label("개별")
        solo_lbl.setStyleSheet(_outline_pill_qss(pal["accent"]))
        solo_lbl.setToolTip("‘이 곳만’ 처리한 카드입니다 — 다른 카드의 일괄 결정이 이 카드를 "
                            "바꾸지 않습니다.\nShift 없이 다시 누르면 일괄 결정으로 돌아갑니다.")
        if not occ.get("solo"):
            solo_lbl.setVisible(False)
        top.addWidget(solo_lbl)
        card._solo_lbl = solo_lbl

        top.addStretch()
        accept_btn = IconButton("check", size=15, role="text_dim")
        reject_btn = IconButton("x", size=15, role="text_dim")

        auto_apply = self._options.get("auto_apply", False)
        if auto_apply:
            accept_btn.setEnabled(False)
            reject_btn.setEnabled(False)
            accept_btn.setCursor(Qt.ArrowCursor)
            reject_btn.setCursor(Qt.ArrowCursor)
        else:
            accept_btn.clicked.connect(lambda _e, o=occ, c=card: self._on_decide(o, c, "accepted"))
            reject_btn.clicked.connect(lambda _e, o=occ, c=card: self._on_decide(o, c, "rejected"))
            accept_btn.setToolTip("수락\n" + self._SOLO_HINT_ACC)
            reject_btn.setToolTip("거절\n" + self._SOLO_HINT_REJ)
            card.setContextMenuPolicy(Qt.CustomContextMenu)
            card.customContextMenuRequested.connect(
                lambda _p, o=occ: self._card_menu(o))

        top.addWidget(accept_btn)
        top.addWidget(reject_btn)
        cl.addLayout(top)

        # 교정 본문 (내부 박스)
        inner_box = QFrame()
        inner_box.setStyleSheet(f"QFrame#inner_{cid} {{ background: {pal['surface']}; border: 1px solid {pal['border']}; border-radius: 6px; }}")
        inner_box.setObjectName(f"inner_{cid}")
        il = QVBoxLayout(inner_box)
        il.setContentsMargins(12, 10, 12, 10)
        il.setSpacing(8)

        orig_row = QHBoxLayout()
        orig_lbl = sub_label("원본")
        orig_lbl.setStyleSheet(f"color: {pal['text_muted']}; border: none; font-weight: normal; width: 30px; background: transparent;")
        # PlainText 고정(escape 불필요·엔티티 원문 그대로) + ZWSP로 어디서든 줄바꿈.
        #   무공백 장문의 '줄바꿈 불가 단위'가 카드 최소 폭을 밀어 올려(실측 339px)
        #   기본 창 크기에서 가로 스크롤을 만들던 원인 제거 — 카드 폭 고정·세로 확장.
        #   사이즈 정책은 기본값 유지 — ZWSP만으로 최소 폭이 글자 1개 수준으로
        #   줄어들고, 커스텀 Ignored 정책은 heightForWidth 계산을 망가뜨려
        #   라벨이 세로로 부풀었다(실측 127px vs 정답 14px).
        orig_val = label(_soft_breakable(data.get("original", "")))
        orig_val.setTextFormat(Qt.PlainText)
        orig_val.setStyleSheet(f"border: none; color: {pal['text_sub']}; background: transparent;")
        orig_val.setWordWrap(True)
        orig_row.addWidget(orig_lbl)
        orig_row.addSpacing(10)
        orig_row.addWidget(orig_val, 1)
        il.addLayout(orig_row)

        divider_line = QFrame()
        divider_line.setFixedHeight(1)
        divider_line.setStyleSheet(f"background: {pal['border']}; border: none;")
        il.addWidget(divider_line)

        corr_row = QHBoxLayout()
        corr_lbl = sub_label("교정")
        corr_lbl.setStyleSheet(f"color: {pal['text_muted']}; border: none; font-weight: normal; width: 30px; background: transparent;")
        
        auto_apply = self._options.get("auto_apply", False)
        is_flag = data.get("source") == "dict_flag"
        # 교정값을 인라인 편집 가능 — 값을 고친 뒤 적용하면 '수정 후 적용'(edit_accept).
        #   검수 필요(dict_flag)는 치환 후보가 없어 원본(original==corrected)을 그대로 채워
        #   두고, 사용자가 올바른 표기로 직접 수정하게 한다. 고치지 않고 적용하면
        #   corrected==original → HWP는 그대로 두고 정오표에만 '검수'로 기록된다
        #   (apply_worker._flag_only / errata_generator의 `is_review and corrected == original`).
        corr_val = GrowingTextEdit(data.get("corrected", ""))
        if is_flag:
            corr_val.setPlaceholderText("올바른 표기로 직접 수정")
            corr_val.setToolTip(
                "검수가 필요한 항목입니다. 올바른 표기로 직접 수정한 뒤 적용(✓)하세요.\n"
                "수정하지 않고 적용하면 본문은 그대로 두고 정오표에만 ‘검수’로 기록됩니다.")
        else:
            corr_val.setToolTip("값을 직접 수정한 뒤 적용(✓)하면 ‘수정 후 적용’으로 반영됩니다.")
        # 전역 QSS의 QTextEdit 규칙(font-size 11px·padding 10px 등)을 전부 명시적으로
        #   덮어써 기존 QLineEdit(전역 12px) 시절과 같은 외형을 유지한다.
        corr_val.setStyleSheet(
            f"QTextEdit{{border:1px solid transparent; border-radius:5px; font-weight:bold; "
            f"font-size:12px; color:{pal['text']}; background:transparent; padding:1px 4px;}}"
            f"QTextEdit:hover{{border:1px dashed {pal['border_strong']};}}"
            f"QTextEdit:focus{{border:1px solid {pal['accent']}; background:{pal['surface']};}}")
        if auto_apply:
            corr_val.setReadOnly(True)
        else:
            corr_val.editingFinished.connect(
                lambda d=data, le=corr_val: self._on_corrected_edited(d, le))
        corr_row.addWidget(corr_lbl)
        corr_row.addSpacing(10)
        corr_row.addWidget(corr_val, 1)
        il.addLayout(corr_row)

        cl.addWidget(inner_box)

        # 이음매 그룹 전파가 corrected를 바꿀 때 이 위젯을 제자리 갱신한다
        #   (_sync_corrected_widgets) — 카드를 재생성하지 않기 위해 참조를 들고 있는다.
        card._corr_val = corr_val

        reason = data.get("description", data.get("reason", ""))
        card._reason_lbl = None
        if reason:
            reason_lbl = sub_label(reason, wrap=True)
            reason_lbl.setStyleSheet(f"color: {pal['text_muted']}; border: none; background: transparent; font-size: 12px;")
            cl.addWidget(reason_lbl)
            card._reason_lbl = reason_lbl

        # 띄어쓰기 일관성 '통일' 카드: 수락/거절이 곧 '문서 전체 통일 방향' 선택이다
        #   (별도 '반대 표기로 통일' 버튼은 2026-07-21 제거 — 사용자가 그 버튼을 못 보고
        #   그냥 '거절'만 하면 두 표기가 문서에 혼재한 채 남는 사용성 결함 때문).
        #   실제 처리는 _set_status → _unify_dialog. 버튼 의미를 툴팁으로 명시한다.
        if not auto_apply and len(self._junction_members(data)) > 1:
            # 이음매 그룹 카드: 이 결정이 겹치는 이음매를 공유한 다른 카드에도 전파된다.
            n = len(self._junction_members(data)) - 1
            _o, _c = data.get("original", ""), data.get("corrected", "")
            accept_btn.setToolTip(
                f"이 이음매를 '{_c}' 쪽으로 결정하고, 같은 이음매를 쓰는 "
                f"다른 항목 {n}건에도 함께 반영합니다.\n" + self._SOLO_HINT_ACC)
            reject_btn.setToolTip(
                f"이 이음매를 '{_o}' 쪽으로 결정하고, 같은 이음매를 쓰는 "
                f"다른 항목 {n}건에도 함께 반영합니다.\n" + self._SOLO_HINT_REJ)
        elif not auto_apply and self._flip_info(data)[0]:
            _o, _c = data.get("original", ""), data.get("corrected", "")
            accept_btn.setToolTip(f"문서 전체를 '{_c}' 표기로 통일합니다.\n"
                                  + self._SOLO_HINT_ACC)
            reject_btn.setToolTip(f"문서 전체를 '{_o}' 표기로 통일합니다.\n"
                                  + self._SOLO_HINT_REJ)

        card._occ = occ
        card._accept_btn = accept_btn
        card._reject_btn = reject_btn
        self._style_card(card)
        return card

    def _restyle_dirty(self):
        """상태·활성 표시가 실제로 달라진 카드만 다시 칠한다.

        _style_card 한 번에 인스턴스 setStyleSheet가 3회(카드+버튼2) 붙어 수백 장을
        무조건 훑으면 그 자체가 프리즈가 된다(카드 생성 4.1ms 중 2.7ms가 setStyleSheet).
        그래서 마지막으로 그린 값(_styled)과 비교해 바뀐 카드만 갱신한다.

        ⚠ 가족 일괄 뒤집기 중(_batch_flip)에는 아무것도 하지 않는다 — 가족 하나가 낱말
          여러 개를 뒤집으므로 낱말마다 훑으면 그 자체가 프리즈다. 끝난 뒤 한 번 재구성한다.
        """
        if self._batch_flip:
            return
        active = self._active_occ_id
        for cd in self._cards:
            key = (cd._occ["status"], cd.property("occ_id") == active,
                   bool(cd._occ.get("solo")))
            if getattr(cd, "_styled", None) != key:
                self._style_card(cd)

    def _style_card(self, card: QFrame):
        st = card._occ["status"]
        card.setProperty("status", st)
        acc = st == "accepted"
        rej = st == "rejected"
        pal = current_palette()
        
        def set_btn(btn, is_on, on_bg):
            if is_on:
                btn.setStyleSheet(f"QPushButton {{ background: {on_bg}; border: none; border-radius: 8px; padding: 4px 9px; min-width: 18px; min-height: 16px; }}")
                btn.set_icon_role("accent_fg")
            else:
                btn.setStyleSheet(f"QPushButton {{ background: {pal['surface']}; border: 1px solid {pal['border_strong']}; border-radius: 8px; padding: 4px 9px; min-width: 18px; min-height: 16px; }}")
                btn.set_icon_role("text_dim")

        set_btn(card._accept_btn, acc, pal["success"])
        set_btn(card._reject_btn, rej, pal["error"])
        
        c_data = card._occ["c"]
        needs_review = _needs_review(c_data)
        border_color = pal["border"]
        bg_color = pal["surface"]
        left_accent = None
        is_active = (card.property("occ_id") == getattr(self, "_active_occ_id", None))

        if acc:
            border_color = pal["success"]
            bg_color = pal["success_bg"]
        elif rej:
            border_color = pal["error"]
            bg_color = pal["error_bg"]
        else:
            # 대기 + 검수 필요(미등재/저신뢰): 카드 배경은 surface 유지(요약 칩·카드 내부
            #   배지의 경고 틴트와 색이 겹쳐 '구분 불가'였던 문제 해결) — 경고 테두리 +
            #   좌측 강조선으로만 '확인 필요'를 표시한다. 배지는 흰 배경 위라 잘 보인다.
            if needs_review:
                border_color = pal.get("warning_border", pal["warning"])
                left_accent = pal["warning"]
            # 단순 클릭으로 선택된 카드는 그레이 계열(테두리·배경)로 표시 — 강조색 대신.
            if is_active:
                border_color = pal["border_strong"]
                bg_color = pal["surface_hover"]

        cid = card.property("occ_id")
        left = f"border-left: 3px solid {left_accent}; " if (left_accent and not acc and not rej) else ""
        card.setStyleSheet(
            f"QFrame#card_{cid} {{ background: {bg_color}; border: 1px solid {border_color}; "
            f"{left}border-radius: 8px; }}")
        solo = bool(card._occ.get("solo"))
        lbl = getattr(card, "_solo_lbl", None)
        # 상태가 실제로 바뀔 때만 건드린다(불필요한 레이아웃 무효화 방지). 이 시점의 라벨은
        #   이미 카드의 자식이라 보이게 해도 최상위 창이 되지 않는다(_create_card 참조).
        if lbl is not None and lbl.isHidden() == solo:
            lbl.setVisible(solo)
        card._styled = (st, is_active, solo)   # _restyle_dirty 비교 기준

    # ── 상태 토글 ─────────────────────────────────
    @staticmethod
    def _short_orig(c: dict, limit: int = 14) -> str:
        orig = c.get("original", "") or ""
        return orig if len(orig) <= limit else orig[:limit] + "…"

    def _set_status(self, occ: dict, card: QFrame, status: str):
        """카드 수락/거절 — 반복 일괄 처리 포함.

        · 사용자가 아직 직접 만지지 않은 같은 단어(ci)의 다른 반복 카드에는 같은
          선택을 자동 전파(auto=True)한다 — 반복 78곳을 78번 클릭하지 않도록.
        · 자동 전파된 카드를 반대로 선택하면 확인 팝업을 띄우고, 확인 시 그
          카드만 반대로 허용(사용자 의도 존중). 전파는 하지 않는다.
        · 직접 선택(by_user)한 카드는 이후 다른 카드발 전파로 덮어쓰지 않는다.
        · ⚠ 예외: 띄어쓰기 일관성 통일 카드(_flip_info)는 '개별 항목 판정'이 아니라
          '문서 전체를 어느 표기로 통일할지'의 선택이라 위 반복 전파 규칙을 타지 않고
          _unify_dialog(그룹 전체 + 반대 방향 동시 처리)로 라우팅한다. 이 라우팅은
          auto 분기보다 우선한다 — 그렇지 않으면 통일로 생성된(auto=True) 반대 카드를
          되돌릴 때 '이 카드만' 팝업이 가로채 통일 복귀가 불가능해진다.
        · ★'이 곳만'(Shift+클릭·우클릭 메뉴)은 이 함수가 아니라 `_set_solo`다. 여기(Shift 없는
          클릭)에 개별 카드가 들어오면 고정을 풀고 일괄 결정으로 처리한다 — 단, 확인 팝업이
          있는 경로(통일 거절·이음매)는 **확인된 뒤에** 푼다(`_apply_unify`·`_do_junction`).
        """
        self._note_interaction()   # 연타 중엔 프리페치를 쉬게 해 클릭 반응을 지킨다
        if occ["status"] == status and not occ.get("solo"):
            # 같은 선택 재클릭 — 자동 전파 상태였다면 '직접 확인'으로 승격만.
            #   (개별 카드는 예외 — Shift 없이 누르면 고정을 풀고 일괄 결정으로 간다.
            #    같은 선택이어도 그 결정을 형제 카드에 퍼뜨리는 것이 그 클릭의 뜻이다.)
            occ["auto"] = False
            occ["by_user"] = True
            return
        # ⚠ 이음매 그룹 라우팅은 _flip_info(낱말 단위 통일)보다 **먼저** 온다.
        #   다중 이음매 낱말('수당수급자확인서'=이음매 2개=상태 4가지)은 accept/reject
        #   1비트로 표현할 수 없어 낱말 단위 통일이 '거절'의 의미를 정의하지 못한다.
        #   실측(2026-07-30): 낱말 단위 flip으로 처리하면 역방향 합성이 전파된 corrected를
        #   original로 재활용해 ① 이미 맞던 표기를 되돌리고 ② 등장 수가 늘어 skip 인덱스가
        #   밀려 오적용이 났다. 이음매 경로는 문서 실재 문자열(original)을 건드리지 않는다.
        if len(self._junction_members(occ["c"])) > 1:
            self._junction_dialog(occ, status)
            return   # ⚠ 아래 코드는 이 경로에서 갱신된 카드 상태를 다시 뒤집는다.
        if self._flip_info(occ["c"])[0]:
            self._unify_dialog(occ, status)
            return   # ⚠ 여기서 반드시 종료 — 아래 코드는 삭제된 카드 위젯을 만진다.
        ci = occ["ci"]
        confirmed = False
        if occ.get("auto"):
            cur_lbl = "수락" if occ["status"] == "accepted" else "거절"
            new_lbl = "수락" if status == "accepted" else "거절"
            ok = self._confirm_popup(
                "반복 항목 반대 처리",
                f"‘{self._short_orig(occ['c'])}’의 반복 항목이 ‘{cur_lbl}’로 일괄 처리되어 "
                f"있습니다.\n이 카드만 ‘{new_lbl}’(반대)로 처리할까요?",
                yes_text=f"이 카드만 {new_lbl}")
            if not ok:
                return
            occ["status"] = status
            occ["auto"] = False
            occ["by_user"] = True
            # '이 카드만' = Shift+클릭과 같은 결정이다 — 같은 '개별' 표지를 달아 둔다.
            occ["solo"] = True
            confirmed = True
        else:
            occ["status"] = status
            occ["auto"] = False
            occ["by_user"] = True
            occ["solo"] = False      # Shift 없이 누른 개별 카드는 일괄 결정으로 돌아온다
            # 같은 단어의 나머지 반복 카드(사용자 미개입)에 동일 선택 전파.
            #   (개별 카드는 by_user라 여기서 이미 빠진다.)
            others = [o for o in self._occ
                      if o["ci"] == ci and o is not occ
                      and not o.get("shadowed") and not o.get("by_user")]
            for o in others:
                o["status"] = status
                o["auto"] = True
            if others:
                lbl = "수락" if status == "accepted" else "거절"
                kept = sum(1 for o in self._occ
                           if o["ci"] == ci and o is not occ and o.get("solo")
                           and not o.get("shadowed") and o["status"] != status)
                self._toast(
                    f"‘{self._short_orig(occ['c'])}’ 반복 {len(others) + 1}항목을 ‘{lbl}’ 선택으로 "
                    f"일괄 처리했습니다." + self._solo_note(kept))
        self._derive(ci)
        # ★겹침 합성을 다시 계산한다(2026-10-17). 여기서 이 교정 하나만 파생하고 끝내던
        #   동안엔, 안쪽 카드('리플렛'→'리플릿')를 전부 거절해도 바깥 카드가 '리플릿 등'으로
        #   남았다 — 적용은 카드 값을 그대로 쓰므로 **거절한 교정이 문서에 들어갔다**
        #   (표적 시험 35건 중 7건). 겹침 쌍은 캐시돼 있어 1ms 미만이다(등장 1,900곳 실측).
        self._compose_overlaps()
        # 전파로 상태가 바뀐 카드만 리스타일(미로드 카드는 생성 시 반영).
        self._restyle_dirty()
        self._scroll_to(card.property("occ_id"))
        self._emit_counts()
        if not confirmed:
            self._check_conflict(ci)

    # ── 이 곳만(개별) 처리 ─────────────────────────
    #   사용자 결정(2026-12-07): 버튼을 늘리지 않고 ✓/✕를 **Shift+클릭**하면 그 카드만 정한다
    #   (발견 경로는 카드 우클릭 메뉴·버튼 툴팁·일괄 결정 팝업의 세 번째 버튼). 그렇게 정한
    #   등장은 `occ["solo"]`로 고정돼 이후 다른 카드의 일괄 결정(반복 전파·용어 통일·이음매)이
    #   바꾸지 않는다. 고정은 그 카드를 Shift 없이 다시 누를 때 풀린다.
    _SOLO_HINT_ACC = "Shift+클릭: 이 곳만 수락(다른 카드에 퍼지지 않음)"
    _SOLO_HINT_REJ = "Shift+클릭: 이 곳만 거절(다른 카드에 퍼지지 않음)"

    def _on_decide(self, occ: dict, card: QFrame, status: str):
        """✓/✕ 클릭 — Shift를 누르고 있으면 이 곳만, 아니면 종전 일괄 결정."""
        if QApplication.keyboardModifiers() & Qt.ShiftModifier:
            self._set_solo(occ, status)
        else:
            self._set_status(occ, card, status)

    def _card_menu(self, occ: dict):
        """카드 우클릭 메뉴 — Shift+클릭을 모르는 교정자도 찾을 수 있는 '이 곳만' 경로."""
        pal = current_palette()
        menu = QMenu(self)
        # 계정 메뉴(app_header)와 같은 생김새. 셀렉터가 있는 스타일시트라 툴팁을 덮지 않는다.
        menu.setStyleSheet(
            f"QMenu{{background:{pal['surface']};color:{pal['text']};"
            f"border:1px solid {pal['border_strong']};border-radius:8px;padding:6px;}}"
            f"QMenu::item{{padding:7px 18px;border-radius:6px;}}"
            f"QMenu::item:selected{{background:{pal['surface_hover']};}}")
        acc = menu.addAction("이 곳만 수락\tShift+클릭")
        rej = menu.addAction("이 곳만 거절\tShift+클릭")
        act = menu.exec(QCursor.pos())
        menu.deleteLater()
        if act is acc:
            self._set_solo(occ, "accepted")
        elif act is rej:
            self._set_solo(occ, "rejected")

    def _has_group(self, occ: dict) -> bool:
        """이 등장의 결정이 Shift 없이 눌렀다면 다른 카드에도 퍼졌는가(개별 처리 안내 여부)."""
        c = occ["c"]
        if len(self._junction_members(c)) > 1 or self._flip_info(c)[0]:
            return True
        return any(o["ci"] == occ["ci"] and o is not occ and not o.get("shadowed")
                   for o in self._occ)

    @staticmethod
    def _solo_note(kept: int, held=()) -> str:
        """일괄 결정 안내에 덧붙이는 개별 카드 문구(없으면 빈 문자열)."""
        out = ""
        if kept:
            out += f"\n개별 처리한 {kept}곳은 그대로 둡니다."
        for x in held:
            out += (f"\n‘{x.get('original', '')}’ 카드는 이 곳만 수락한 자리가 있어 "
                    f"이번 결정에서 뺐습니다 — 직접 정하세요.")
        return out

    def _set_solo(self, occ: dict, status: str):
        """이 곳만 수락/거절 — 이 등장 하나만 정하고 아무 데도 퍼뜨리지 않는다.

        · 반복 전파·용어 통일(_unify_dialog)·이음매(_junction_dialog) 라우팅을 **모두 건너뛴다**.
          일관성 카드도 여기서는 '문서 전체 표기 선택'이 아니라 그 자리 하나의 결정이다
          (사용자 결정 2026-12-07 — 의도적으로 두 표기를 남기는 것을 허용).
        · 겹침 합성(_compose_overlaps)은 **그대로 돈다** — 전파가 아니라, 안쪽 카드의 거절이
          바깥 카드 값에 실제로 반영되게 하는 장치다(빼면 거절한 교정이 문서에 들어간다).
        · 같은 상태를 Shift+클릭하면 상태는 그대로 두고 고정만 한다(일괄 처리된 카드를 지키기).
        """
        self._note_interaction()
        occ["status"] = status
        occ["auto"] = False
        occ["by_user"] = True
        occ["solo"] = True
        self._derive(occ["ci"])
        self._compose_overlaps()
        self._restyle_dirty()
        self._scroll_to(occ["uid"])
        self._emit_counts()
        if self._has_group(occ):
            lbl = "수락" if status == "accepted" else "거절"
            self._toast(f"‘{self._short_orig(occ['c'])}’ 이 곳만 ‘{lbl}’했습니다.\n"
                        f"다른 카드의 일괄 결정은 이 카드를 바꾸지 않습니다.",
                        title="이 곳만 처리")

    def _on_corrected_edited(self, data: dict, le):
        """교정값 인라인 수정 — 값이 바뀌면 correction에 반영하고 '수정 후 적용' 표시.

        같은 단어의 반복 카드는 동일 correction(dict)을 공유하므로 값은 즉시 일관 적용된다
        (다른 카드의 입력칸 텍스트는 다음 재구성 때 갱신). 적용 시 corrected는 수정값을 쓴다.
        """
        new = le.text().strip()
        old = data.get("corrected", "")
        if not new or new == old:
            return
        data["corrected"] = new
        data["_edited"] = True
        # 어절 경계 판정(_mark_stem_boundary_skips)은 교정값에 의존한다 — 메모를 지워
        #   다음 재판정 때 이 교정의 등장만 다시 계산되게 한다.
        for o in self._occ:
            if o["c"] is data:
                o.pop("_stem_done", None)
        # 안쪽 카드 값을 고쳤으면 그것을 품은 바깥 카드의 합성 값도 따라가야 한다
        #   (_set_status의 합성 재계산 주석 — 적용은 카드 값을 그대로 쓴다).
        self._compose_overlaps()
        self._refresh_preview(defer=True)
        self._emit_counts()   # '직접수정' 집계 칩 즉시 갱신

    def _check_conflict(self, ci: int):
        # 개별(이 곳만) 등장은 사용자가 일부러 갈라 둔 자리라 '엇갈림'으로 세지 않는다.
        sts = [o["status"] for o in self._occ if o["ci"] == ci and not o.get("solo")]
        if "accepted" in sts and "rejected" in sts:
            orig = self._corrections[ci].get("original", "")
            n_acc = sts.count("accepted")
            n_rej = sts.count("rejected")
            self._warn_popup(
                "반복 항목 처리가 엇갈립니다",
                f"‘{orig}’의 반복 {len(sts)}곳 처리가 엇갈립니다 "
                f"(수락 {n_acc} · 거절 {n_rej}).\n의도한 것인지 확인하세요.")

    def _warn_popup(self, title: str, message: str):
        """경고 팝업(모달). 반복 항목 상충 등 사용자 확인이 필요한 안내에 사용."""
        from PySide6.QtWidgets import QMessageBox
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(title)
        box.setText(message)
        box.setStandardButtons(QMessageBox.Ok)
        box.exec()

    def _confirm_popup(self, title: str, message: str, yes_text: str = "확인") -> bool:
        """확인/취소 팝업 — 자동 일괄 처리된 반복 카드를 반대로 뒤집을 때 의도 확인.
        기본 버튼은 '취소'(실수 방지) — 반대 처리는 의도적 클릭이어야 한다."""
        from PySide6.QtWidgets import QMessageBox
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(title)
        box.setText(message)
        yes = box.addButton(yes_text, QMessageBox.AcceptRole)
        cancel = box.addButton("취소", QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        return box.clickedButton() is yes

    def _derive(self, ci: int, occs=None):
        """occurrence 상태 → 고유 교정의 적용 상태 + 부분거절 skip 인덱스 산출.
        occ는 self._occ의 문서 등장 순(=브리지 RepeatFind 순)과 일치한다.
        occs를 주면 그 목록을 쓴다(_derive_all의 한 번 훑기 결과 재사용)."""
        if occs is None:
            occs = [o for o in self._occ if o["ci"] == ci]
        c = self._corrections[ci]
        
        if not occs:
            if "skip_occurrences" not in c:
                c["skip_occurrences"] = []
            return
            
        # 카드 상태 집계는 '보이는(shadowed 아닌)' 등장만 본다.
        visible_sts = [o["status"] for o in occs if not o.get("shadowed")]
        
        if "accepted" in visible_sts:
            c["status"] = "accepted"
        elif "rejected" in visible_sts:
            c["status"] = "rejected"
        else:
            c["status"] = "pending"
        # 적용에서 제외(skip)할 등장 인덱스(0-based, 문서 등장 순 = 브리지 RepeatFind 순).
        #   · 보이는(shadowed 아님) 등장: 사용자가 수락하지 않은 것만 skip.
        #   · shadowed(겹침) 등장은 skip하지 '않는다'. 겹친 긴 교정이 부분문자열을 그대로
        #     두는 경우(띄어쓰기·외래어 등, 예: '뱃지만들기'→'뱃지 만들기')엔 짧은 교정이
        #     그 자리도 정규화해야 문서가 일관된다(→'배지 만들기'). 긴 교정이 부분문자열을
        #     없애는 경우(예: '뱃지를'→'배지를')엔 RepeatFind가 그 자리를 아예 못 찾으므로
        #     skip하지 않아도 무해하다. ⚠ shadowed를 skip 인덱스에 넣으면 적용 시점에 등장
        #     집합이 달라져(긴 교정 선적용으로 텍스트 변형) 인덱스가 밀려 '수락 등장 미적용·
        #     거절 등장 오적용' 버그가 났다 → 넣지 않는다. (조사 잉여 변형은 분석 단계
        #     drop_redundant_josa_variants가 별도 제거 — consistency_pass 참조.)
        #   · excluded(어절 base 불일치 복합어, 예 '성장단계별') 등장: 항상 skip. 원문이
        #     부분문자열로 잡히지만 근거 수치(다수결 base)에 포함 안 된 자리라 치환 금지.
        #   ⚠ 판정식은 `core.models.occurrence_skipped` **하나뿐**이다 — 적용 워커의
        #     좌표계 보정(`_plan_occurrences`)이 같은 목록을 다시 만들기 때문에, 여기서만
        #     고치면 그쪽이 조용히 되돌린다(그 함수 주석의 실측 사고 참조).
        from core.models import occurrence_skipped
        c["skip_occurrences"] = [k for k, o in enumerate(occs)
                                 if occurrence_skipped(o)]
        # 본문 실등장 수 — 적용 후 '수락 등장 수 vs 실제 치환 수' 대조(부분 반영 감지)용.
        #   apply_worker가 (occurrences − skip) > replaced 면 실패 항목으로 표출한다
        #   (수락한 교정이 조용히 일부만 반영되는 치명 오류 방지 — 사용자 보고 2026-07-03).
        #   ⚠ 겹침 shadowed(excluded 아님)는 세지 않는다(2026-07-06 거짓 '부분 반영' 보고):
        #   '메세지를'의 등장 5곳 중 4곳이 '키메세지를' 카드에 가려진 경우, 적용 시 더 긴
        #   카드가 먼저 치환해 그 자리를 소진하므로 이 카드의 replaced는 1이 정상이다.
        #   shadowed를 세면 기대 5 vs 실제 1로 멀쩡한 교정이 실패 항목에 오른다.
        #   (excluded는 skip_occurrences에 들어 있어 apply_worker가 빼 주므로 계속 센다.)
        c["occurrences"] = sum(1 for o in occs if o["pos"] is not None
                               and not (o.get("shadowed") and not o.get("excluded")))

    def _derive_all(self):
        # ci별 등장을 **한 번만** 훑어 모은다 — 교정마다 self._occ 전체를 재스캔하면
        #   O(교정수 × 등장수)라 항목이 많은 원고에서 클릭마다 헛비용이 붙는다.
        groups = {}
        for o in self._occ:
            groups.setdefault(o["ci"], []).append(o)
        for ci in range(len(self._corrections)):
            self._derive(ci, groups.get(ci, []))
        return self._compose_overlaps()

    # ══════════════════════════════════════════════
    # 겹치는 교정의 합성 — **카드가 실제 결과를 보여주게**
    # ══════════════════════════════════════════════
    def _overlap_pairs(self) -> list:
        """겹치는 등장 쌍 [(겉 uid, 겉 ci, 속 ci, 속 pos)…] — **위치는 검수 중 불변**이라
        한 번만 만들고 캐시한다.

        ⚠ 등장마다 다른 등장을 전수 비교하면 O(등장²)라, 등장 수천 개 문서에서 클릭마다
          수백 ms가 붙는다(memory: review-card-list-perf). 시작 위치로 정렬한 뒤 스택으로
          훑으면 O(n log n)이고, 스택 바닥이 곧 **가장 바깥 구간**이다.
        """
        cached = getattr(self, "_ov_pairs", None)
        if cached is not None:
            return cached
        spans = []
        for o in self._occ:
            s0, e0 = o.get("pos"), o.get("end")
            if isinstance(s0, int) and isinstance(e0, int) and e0 > s0:
                spans.append((s0, e0, o["ci"], o["uid"]))
        spans.sort(key=lambda t: (t[0], -(t[1] - t[0])))
        pairs, stack = [], []
        for s0, e0, ci, uid in spans:
            while stack and stack[-1][1] <= s0:
                stack.pop()
            if stack:
                out = stack[0]                      # 가장 바깥 구간
                pairs.append((out[3], out[2], ci, s0, uid))
            stack.append((s0, e0, ci, uid))
        self._ov_pairs = pairs
        return pairs

    def _compose_overlaps(self) -> set:
        """겹치는 교정이 한 자리에서 만들 **최종 문자열**을 겉 카드의 교정값에 반영한다.
        반환: 값이 바뀐 correction의 id 집합(호출부가 입력칸을 제자리 갱신한다).

        ★왜 필요한가(사용자 보고 2026-08-10):
          '리플렛등'은 의존명사 띄어쓰기 카드라 교정값이 **'리플렛 등'**으로 만들어진다.
          그런데 같은 자리에 '리플렛'→'리플릿' 카드가 겹쳐 있어 실제로 문서에 남는 것은
          **'리플릿 등'**이다. 사용자는 카드에 적힌 '리플렛 등'을 보고 수락하는데 결과는
          다른 문자열이었다 — **판단의 근거가 틀린 것**이라 산출물 불일치보다 나쁘다.

        ⚠ 합성은 **거절에 따라 되돌아간다.** 안쪽 카드('리플렛'→'리플릿')를 거절하면
          겉 카드는 다시 '리플렛 등'이 된다. 그래서 원래 값을 `_compose_base`에 간직하고
          상태가 바뀔 때마다(`_derive_all`) 다시 계산한다.
        ⚠ 사용자가 교정값을 직접 고친 카드(`_edited`)는 **건드리지 않는다** — 사람의
          입력을 자동 계산이 덮어쓰면 안 된다.
        ⚠ 한 교정의 등장들이 서로 다른 결과를 내면 합성하지 않는다 — 카드 하나가 두
          문자열을 보여줄 수 없고, 하나만 고르면 나머지 자리에서 거짓말이 된다.
        """
        occ_by_uid = {o["uid"]: o for o in self._occ}

        def alive(o):
            return (o is not None and o.get("status") != "rejected"
                    and o["c"].get("status") != "rejected")

        def flag_only(ci):
            """고칠 말이 없는 '검수 필요' 카드(원문 = 교정문)인가 — 합성 전 값으로 판정."""
            c = self._corrections[ci]
            return (c.get("source") == "dict_flag"
                    and (c.get("_compose_base") or c.get("corrected", ""))
                    == c.get("original", ""))

        # 겉 등장(uid)별로 그 안에 든 속 교정들을 모은다 — 살아 있는 것만.
        by_outer, part_n = {}, {}
        for out_uid, out_ci, in_ci, in_pos, in_uid in self._overlap_pairs():
            o_out, o_in = occ_by_uid.get(out_uid), occ_by_uid.get(in_uid)
            if not (alive(o_out) and alive(o_in)):
                continue
            # ★겉이 '검수 필요' 카드면 **제외(excluded)된 조각은 합성하지 않는다**(사용자 결정
            #   2026-10-17). '수락 구간 안의 제외 조각은 합성한다'는 규칙의 전제는 "편집자가
            #   이미 그 구간을 고치기로 했다"인데, 검수 필요 카드의 수락은 '확인했다'일 뿐 고치기로
            #   한 게 아니다. 그대로 두면 어절 경계 규칙이 일부러 보호한 자리가 검수 카드 수락
            #   하나로 띄어졌다 — '국가형긴급복지지원' 안의 '긴급복지지원'→'긴급복지 지원'이
            #   합성돼 낱말이 '국가형긴급복지 지원'이 됐다(감사 실측: 20원고 중 3개·4장).
            #   ⚠ 같은 자리의 중복 카드('테이블수' 검수 + '테이블수'→'테이블 수')는 제외 조각이
            #     아니라 그대로 합성한다 — 사실상 띄어쓰기 카드를 보여 주는 것이라 무해하다.
            if o_in.get("excluded") and flag_only(out_ci):
                continue
            by_outer.setdefault((out_uid, out_ci), []).append((in_pos, in_ci))
        for o in self._occ:
            if alive(o) and isinstance(o.get("pos"), int):
                part_n[o["ci"]] = part_n.get(o["ci"], 0) + 1

        per_ci = {}
        for (_uid, ci), ins in by_outer.items():
            cur = (self._corrections[ci].get("_compose_base")
                   or self._corrections[ci].get("corrected", ""))
            for _pos, ci2 in sorted(ins, key=lambda t: t[0]):
                io_ = self._corrections[ci2].get("original", "")
                ic_ = self._corrections[ci2].get("corrected", "")
                if io_ and io_ in cur:
                    cur = cur.replace(io_, ic_, 1)
            per_ci.setdefault(ci, []).append(cur)

        changed = set()
        for ci, c in enumerate(self._corrections):
            if c.get("_edited"):
                continue
            base = c.get("_compose_base") or c.get("corrected", "")
            composed = per_ci.get(ci) or []
            vals = set(composed)
            # 겹치지 않는 등장이 하나라도 있으면 그 자리는 base 그대로다.
            if part_n.get(ci, 0) > len(composed):
                vals.add(base)
            want = vals.pop() if len(vals) == 1 else base
            if want != c.get("corrected", ""):
                c.setdefault("_compose_base", base)
                c["corrected"] = want
                changed.add(id(c))
        if changed:
            self._sync_corrected_widgets(changed)
        return changed

    # ══════════════════════════════════════════════
    # 용어 일관성 통일 (일관성 카드 = 문서 전체 표기 선택)
    # ══════════════════════════════════════════════
    def _count_substring(self, s: str) -> int:
        """본문에서 s의 비중첩 등장 수 — 등장 탐색(_build_occurrences)·브리지
        RepeatFind와 같은 부분문자열 규칙이라 '실제로 바뀌는 곳' 수와 일치한다."""
        text = self._full_text
        if not s or not text:
            return 0
        n, start = 0, 0
        while True:
            i = text.find(s, start)
            if i < 0:
                return n
            n += 1
            start = i + len(s)

    def _flip_info(self, c: dict):
        """(방향 뒤집기 가능 여부, 반대 원문(=corrected)의 본문 등장 수).

        일관성 '통일' 카드(consistency_flip 마커)만 대상 — 통일 방향이 옳고 그름이
        아닌 편집 선택인 카드에 한정한다. ⚠ 규범 교정(norm_map 등)에 열면 비표준
        표기로의 통일을 조장하므로 마커 없는 카드는 항상 불가. 안전을 위해 순수
        띄어쓰기 차이(글자 불변)와 반대 표기의 실제 존재를 재확인한다.
        """
        if not c.get("consistency_flip") or not self._full_text:
            return False, 0
        orig = c.get("original", "") or ""
        corr = c.get("corrected", "") or ""
        if not orig or not corr or orig == corr:
            return False, 0
        if orig.replace(" ", "") != corr.replace(" ", ""):
            return False, 0
        # 카드를 만들 때마다(툴팁 판정) 본문 전수 탐색이 돌아 목록이 길수록 헛비용이
        #   쌓인다 — 본문은 검수 중 불변이라 (원문, 교정) 쌍으로 캐시한다.
        key = (orig, corr)
        hit = self._flip_cache.get(key)
        if hit is None:
            n = self._count_substring(corr)
            hit = self._flip_cache[key] = ((n > 0), n)
        return hit

    # ── 이음매(junction) 그룹 ──────────────────────
    def _junction_members(self, c: dict) -> list:
        """같은 이음매 그룹의 교정 목록(자기 포함). 그룹이 없으면 자기 하나만.

        그룹은 워커 [9.6] core.junction_pass가 부여한다 — 중첩 낱말이 같은 띄어쓰기
        이음매를 서로 반대로 결정하는데 **양쪽 다 문서 근거가 약해** 자동 판정을
        할 수 없는 경우다(근거가 명확하면 거기서 이미 보존/정합으로 끝난다).
        """
        g = c.get("junction_group") or ""
        if not g:
            return [c]
        # ⚠ _create_card가 카드마다 부르므로 전수 스캔을 두면 목록 길이의 제곱이 된다
        #   (690장 기준 수십만 회 — 카드 생성 4.1ms 예산에 그대로 얹힌다).
        #   교정 목록은 _apply_unify의 append 말고는 변하지 않으므로 길이로 무효화한다.
        if getattr(self, "_jmap_n", -1) != len(self._corrections):
            self._jmap = {}
            for x in self._corrections:
                k = x.get("junction_group") or ""
                if k:
                    self._jmap.setdefault(k, []).append(x)
            self._jmap_n = len(self._corrections)
        return self._jmap.get(g) or [c]

    def _junction_plan(self, c: dict, status: str):
        """이 카드의 결정을 그룹에 전파한 결과를 미리 계산 → [(교정dict, 새 corrected)].

        수락 = 이 카드의 교정 표기(corrected) 이음매를 채택,
        거절 = 원문 표기(original) 이음매를 채택. 둘 다 **공백만** 결정하며 original은
        건드리지 않는다(junction_pass 불변식 (1)).
        """
        from core import junction_pass as _jp
        orig, corr = c.get("original", "") or "", c.get("corrected", "") or ""
        word = orig.replace(" ", "")
        decided = _jp.spaces_of(corr if status == "accepted" else orig)
        plan = []
        for m in self._junction_members(c):
            m_orig = m.get("original", "") or ""
            m_word = m_orig.replace(" ", "")
            new_sp = _jp.propagate(word, decided, m_word,
                                   _jp.spaces_of(m.get("corrected", "") or ""))
            new = _jp.apply_spaces(m_word, new_sp)
            # 이 결정이 대상의 이음매를 전부 지배하는가. 아니면 남은 이음매는
            #   사용자가 따로 결정해야 하므로 상태를 확정하지 않는다.
            settled = (m is c) or not (set(new_sp) - _jp.governed(word, m_word))
            plan.append((m, new, settled))
        return plan

    def _junction_hold(self, c: dict, status: str, plan: list, active_occ=None):
        """이음매 결정이 건드리지 않는 개별(이 곳만) 등장 — (그대로 두는 곳 수, 결정에서 빼는
        교정들, 값을 두고 상태만 바꾸는 교정의 id 집합).

        · 개별 등장의 **상태**는 바꾸지 않는다. 결과가 실제로 달라지는 곳만 센다.
        · 교정값(corrected)은 그 교정의 **모든 등장이 공유**한다. 그래서 '이 곳만 수락'한 자리가
          있는 교정의 값을 바꾸면 사용자가 수락한 표기가 몰래 달라진다 → 그 교정은 이번 결정에서
          통째로 뺀다(사용자가 고친 값 `_edited`를 통일이 건너뛰는 것과 같은 처리).
          예외: 누른 카드 자신을 **거절**하는 경우 — 값을 원문으로 되돌릴 필요 없이 상태만 거절로
          바꾸면 되므로 값을 그대로 두고(개별 수락 자리는 그 값으로 남는다) 나머지만 거절한다.
        active_occ: 지금 누른 등장 — 이 결정으로 고정이 풀리므로 개별로 치지 않는다.
        """
        kept, held, keep_value = 0, [], set()
        for m, new, settled in plan:
            solos = [o for o in self._occ
                     if o["c"] is m and o.get("solo") and o is not active_occ
                     and not o.get("shadowed")]
            if not solos:
                continue
            m_orig = m.get("original") or ""
            if new != (m.get("corrected") or "") and any(
                    o["status"] == "accepted" for o in solos):
                if m is c and new == m_orig:
                    keep_value.add(id(m))
                else:
                    held.append(m)
                    continue
            if new == m_orig:
                want = "rejected"
            elif settled:
                want = "accepted"
            else:
                continue                  # 상태를 건드리지 않는 카드
            kept += sum(1 for o in solos if o["status"] != want)
        return kept, held, keep_value

    def _junction_dialog(self, occ: dict, status: str):
        """이음매 결정 확인 팝업 — 그룹 전체에 어떻게 반영되는지 미리 보여준다.
        세 번째 버튼 '이 곳만'은 그룹에 퍼뜨리지 않고 이 카드 하나만 정한다(_set_solo)."""
        c = occ["c"]
        plan = self._junction_plan(c, status)
        kept, held, _kv = self._junction_hold(c, status, plan, active_occ=occ)
        lines = []
        for m, new, settled in plan:
            m_orig = m.get("original", "")
            if any(m is h for h in held):
                continue                  # 안내 끝의 _solo_note가 따로 알린다
            if new == m_orig:
                lines.append(f"· {m_orig} — 원문 유지")
            elif settled:
                lines.append(f"· {m_orig} → {new}")
            else:
                # 남은 이음매가 있어 이 카드는 아직 확정하지 않는다(별도 결정).
                lines.append(f"· {m_orig} → {new}  (남은 띄어쓰기는 따로 결정)")
        target = (c.get("corrected") if status == "accepted"
                  else c.get("original"))
        lbl = "수락" if status == "accepted" else "거절"
        choice = LightConfirmDialog.choose(
                self, "띄어쓰기 이음매 결정",
                f"'{target}' 쪽으로 결정합니다.\n"
                f"같은 이음매를 쓰는 항목이 함께 조정됩니다.\n\n"
                + "\n".join(lines) + self._solo_note(kept, held),
                yes_text="함께 결정", alt_text=f"이 곳만 {lbl}")
        # 팝업 테어다운을 먼저 끝낸다(유령 창 방지 — _unify_dialog와 같은 이유).
        if choice == "yes":
            QTimer.singleShot(0, lambda: self._do_junction(occ, status))
        elif choice == "alt":
            QTimer.singleShot(0, lambda: self._set_solo(occ, status))

    def _do_junction(self, occ: dict, status: str):
        """이음매 결정 반영 — corrected만 고치고 그룹 상태를 함께 확정한다.

        ⚠ **카드 목록을 재구성하지 않는다.** 원문(original)이 그대로이므로 등장 위치·
        개수가 변하지 않는다 — 즉 `_sync_cards`도 앵커 복원도 필요 없고, 바뀐 카드만
        다시 칠하면 된다([[review-card-list-perf]]의 '상태만 바뀌면 _restyle_dirty' 경로).
        ⚠ 개별(이 곳만) 등장은 상태를 바꾸지 않고, 개별 수락 자리가 있는 교정은 값을 바꾸지
          않는다(_junction_hold). 누른 카드 자신의 고정은 이 결정으로 풀린다.
        """
        c = occ["c"]
        occ["solo"] = False          # Shift 없이 눌러 확인했다 = 일괄 결정으로 돌아온다
        plan = self._junction_plan(c, status)
        _kept, held, keep_value = self._junction_hold(c, status, plan)
        held_ids = {id(m) for m in held}
        changed = set()
        for m, new, settled in plan:
            if id(m) in held_ids:
                continue
            if new != (m.get("corrected") or "") and id(m) not in keep_value:
                m["corrected"] = new
                changed.add(id(m))
                # 어절 경계 판정은 corrected에 의존한다 — 메모를 지워 재계산시킨다
                #   (_on_corrected_edited와 같은 처리).
                for o in self._occ:
                    if o["c"] is m:
                        o.pop("_stem_done", None)
            # 교정할 것이 없어진 카드는 '거절'로 확정한다(원문 유지 = 할 일 없음).
            #   남은 이음매가 있는 카드는 **상태를 건드리지 않는다** — 사용자가 판단하지
            #   않은 띄어쓰기를 자동 수락하지 않기 위함이다(governed 참조).
            if new == (m.get("original") or ""):
                m_status = "rejected"
            elif settled:
                m_status = "accepted"
            else:
                continue
            for o in self._occ:
                if o["c"] is m and not o.get("solo"):
                    o["status"] = m_status
                    o["auto"] = False
                    o["by_user"] = True
        if changed:
            # excluded 판정이 바뀔 수 있으므로 경계·겹침을 다시 본다(위치는 불변).
            self._mark_stem_boundary_skips()
            self._resolve_overlaps()
            self._sync_corrected_widgets(changed)
        self._mark_active_occ(occ)
        self._derive_all()
        self._restyle_dirty()
        self._refresh_preview(defer=True)
        self._emit_counts()
        others = len(plan) - 1 - len(held)
        if others > 0 or held:
            self._toast(f"같은 이음매를 쓰는 항목 {max(others, 0)}건에 함께 반영했습니다."
                        + self._solo_note(_kept, held),
                        title="띄어쓰기 이음매 결정")
        self._scroll_to(occ["uid"])

    def _sync_corrected_widgets(self, changed_ids: set):
        """전파로 corrected가 바뀐 카드의 입력칸·사유 라벨을 제자리 갱신."""
        for card in self._cards:
            data = getattr(card, "_occ", {}).get("c") if hasattr(card, "_occ") else None
            if data is None or id(data) not in changed_ids:
                continue
            le = getattr(card, "_corr_val", None)
            if le is not None and le.text() != data.get("corrected", ""):
                # ⚠ editingFinished가 되울려 _on_corrected_edited가 '직접수정'으로
                #   집계하지 않도록 시그널을 잠시 막는다.
                le.blockSignals(True)
                le.setPlainText(data.get("corrected", ""))
                le.blockSignals(False)
            lbl = getattr(card, "_reason_lbl", None)
            if lbl is not None:
                want = data.get("description", data.get("reason", ""))
                if want and lbl.text() != want:
                    lbl.setText(want)

    def _unify_dialog(self, occ: dict, status: str):
        """일관성 카드 수락/거절 = 문서 전체 통일 방향 선택.

        수락 → 교정 표기(corrected)로 통일, 거절 → 원문 표기(original)로 통일. 같은 낱말의
        통일 카드 전부가 함께 움직이며(`_unify_members`), 다른 카드에서 다시 고르면 그쪽으로
        옮겨 간다(대칭).
        ★수락은 **확인 팝업 없이** 바로 반영하고 토스트로 알린다(사용자 결정 2026-10-19 — 제안대로
        통일하는 것은 카드에 이미 적힌 결과라 팝업이 정보 없이 조작만 한 번 더 시켰다). 거절은
        다수 표기 쪽을 바꾸는 방향이라 무엇이 몇 곳 바뀌는지 팝업으로 보여 주고 확인받는다.
        ★거절 팝업의 세 번째 버튼 '이 곳만 거절'(사용자 결정 2026-12-07) — 교정자가 '문서 전체가
        바뀐다'는 것을 처음 알게 되는 바로 그 자리에서 이 카드 하나만 원문대로 둘 수 있게 한다.
        ⚠ 개별(이 곳만) 등장은 통일이 바꾸지 않는다 — 안내에 그 수를 함께 적는다(_unify_hold).
        """
        c = occ["c"]
        orig, corr = c.get("original", ""), c.get("corrected", "")
        target = corr if status == "accepted" else orig
        lines = "\n".join(f"· '{f}' {n}곳 → '{target}'"
                          for f, n in self._unify_plan(c, target, active_occ=occ))
        kept, held = self._unify_hold(c, target, active_occ=occ)
        note = self._solo_note(kept, held)
        if status == "accepted":
            self._do_unify(occ, target)
            self._toast(f"문서 전체를 '{target}' 표기로 통일했습니다."
                        + (f"\n{lines}" if lines else "") + note, title="용어 일관성 통일")
            return
        choice = LightConfirmDialog.choose(
                self, "용어 일관성 통일",
                f"문서 전체를 '{target}' 표기로 통일합니다."
                + (f"\n\n{lines}" if lines else "") + (f"\n{note}" if note else ""),
                yes_text="전체 통일", alt_text="이 곳만 거절")
        # 팝업이 완전히 닫힌 '다음 틱'에 실행 — 아래 작업(재판정·카드 재생성·미리보기
        #   재렌더)이 큰 문서에서 UI를 수 초 점유하는데, 팝업 창이 파괴되기 전에
        #   프리즈가 시작되면 빈 유령 창(응답 없는 흰 창)으로 화면에 남는다(사용자 보고).
        #   singleShot(0)으로 대화상자 테어다운을 먼저 완료시킨다.
        if choice == "yes":
            QTimer.singleShot(0, lambda: self._do_unify(occ, target))
        elif choice == "alt":
            QTimer.singleShot(0, lambda: self._set_solo(occ, "rejected"))

    def _do_unify(self, occ: dict, target: str):
        """_unify_dialog의 실제 반영.

        ⚠ **카드 목록을 재구성하지 않는다**(2026-07-27 성능 수정). 통일이 실제로 바꾸는
          것은 ① 같은 낱말 카드들의 수락/거절 상태·교정값과, ② 카드 없던 표기에 합성한 교정의
          등장 몇 개다. 예전에는 그 둘을 반영하려고 _rebuild_cards로 카드를 전부 파괴한 뒤,
          조작한 카드가 다시 나올 때까지 **0번부터 동기 재생성**했다 — 비용이 '조작한 카드의
          목록 위치'에 비례해, 목록 후반으로 갈수록 무한정 느려졌다(실측: 20번째 0.8초 →
          400번째 3.6초 → 690번째 6.2초). 이제 상태만 바뀌면 다시 칠하기만 하고, 등장이
          늘어난 경우에만 그 카드들을 제자리에 끼워 넣는다.
        """
        self._apply_unify(occ["c"], target, active_occ=occ)
        # 처리한 카드를 목록 맨 위로 올리고 미리보기도 그 자리로 — **일반 카드와 완전히
        #   같은 마무리**다(`_set_status` 끝의 `_scroll_to`). 예전엔 앵커 복원으로 카드를
        #   '있던 자리에 그대로' 두었는데, 다른 카드는 전부 위로 정렬되는 터라 일관성
        #   카드만 제자리에 남아 처리됐는지 헷갈렸다(사용자 보고 2026-07-27).
        #   역방향 카드가 끼어들어 위치가 밀려도 `_place_card`가 정착까지 재조준한다.
        self._scroll_to(occ["uid"])

    # ── 카드 목록 스크롤 ───────────────────────────
    #   (`_capture_card_anchor`/`_restore_card_anchor`는 2026-07-27 삭제 — 전량 재구성
    #    뒤 '있던 자리'로 되돌리기 위한 장치였는데, 재구성 자체가 없어졌고 일관성 카드도
    #    일반 카드처럼 `_scroll_to`로 맨 위 정렬하도록 통일해 쓰는 곳이 사라졌다.)

    def _place_card(self, occ: dict, offset: int, smooth: bool = False,
                    attempt: int = 0, prev_y: int | None = None, on_done=None):
        """카드가 뷰포트 안 `offset` 위치에 오도록 스크롤 — **위치가 안정될 때까지** 반복.

        ⚠ 카드를 새로 만든 직후엔 pos()가 한 번에 확정되지 않는다: 각 카드의 높이가
        heightForWidth로 여러 레이아웃 패스에 걸쳐 풀리며 위치가 계단식으로 밀린다
        (실측 y: 0 → 877 → 2953). 한 틱만 미뤄 읽으면 중간값을 잡아 화면이 엉뚱한 데
        멈춘다 — 직전 측정과 같아질 때까지(=레이아웃 정착) 다시 잰다.
        """
        def step():
            sb = self._card_scroll.verticalScrollBar()
            card = next((cd for cd in self._cards if cd._occ is occ), None)
            if card is None:
                if on_done:
                    on_done()
                return
            y = card.pos().y()
            target = max(0, min(sb.maximum(), y - offset))
            if smooth and hasattr(self, "_card_smooth"):
                self._card_smooth.anim.stop()
                self._card_smooth._target_value = target
                self._card_smooth.anim.setStartValue(sb.value())
                self._card_smooth.anim.setEndValue(int(target))
                self._card_smooth.anim.start()
            else:
                if hasattr(self, "_card_smooth"):
                    self._card_smooth.anim.stop()   # 진행 중 부드러운 스크롤 무효화
                    self._card_smooth._target_value = target
                sb.setValue(target)
            if attempt < 6 and y != prev_y:
                self._place_card(occ, offset, smooth, attempt + 1, y, on_done)
            elif on_done:
                on_done()      # 위치 정착 완료 — 호출자가 화면 갱신을 재개할 시점

        QTimer.singleShot(0, step)

    # ── 카드 목록 증분 갱신 ────────────────────────
    def _sync_rep_label(self, card) -> bool:
        """카드의 '반복 k/N' 표시를 현재 등장 상태에 맞춘다(바뀌었으면 True).

        ⚠ 카드가 **이미 화면 트리에 붙은 뒤에만** 부를 것 — 부모 없는 위젯을 보이게
        하면 최상위 창이 뜬다(_create_card의 경고 참조). 카드 생성 시점엔 부르지 않고
        처음부터 올바른 텍스트로 만든다.
        """
        want = _rep_text(card._occ)
        lbl = getattr(card, "_rep_lbl", None)
        if lbl is None or lbl.text() == want:
            return False
        lbl.setText(want)
        lbl.setVisible(bool(want))
        return True

    def _sync_cards(self, prev_last_uid):
        """등장 목록이 바뀐 뒤(역방향 교정 합류) 카드 목록을 **증분** 맞춘다.

        전량 파괴 후 0번부터 다시 만들던 _rebuild_cards를 대체한다. 살아 있는 카드는
        그대로 두고 ① 이제 숨겨야 할 카드만 제거, ② 새로 생긴 등장의 카드만 제자리에
        삽입한다. 통일 1회가 만드는 카드는 보통 한 자릿수라 비용이 목록 길이와 무관해진다.

        prev_last_uid: 재정렬 전 '마지막으로 훑은 등장'의 uid. 새 등장이 그 앞에 끼어들면
        로드 경계(_loaded_card_count)가 밀리므로 uid로 다시 찾는다.

        ⚠ 가족 일괄 뒤집기 중(_batch_flip)에는 건너뛴다 — 그 구간엔 카드가 아예 없고,
          끝난 뒤 _rebuild_cards가 한 번에 만든다(_restyle_dirty와 같은 이유).
        """
        if self._batch_flip:
            return
        boundary = (self._occ_pos.get(prev_last_uid, -1) + 1) if prev_last_uid is not None else 0
        boundary = max(boundary, 0)
        self._loaded_card_count = boundary

        # 이미 화면에 있는 카드는 필터 재판정에서 살려 둔다 — 일반 카드 경로(_set_status)도
        #   상태가 바뀌었다고 카드를 걷어내지 않는다(필터는 목록을 다시 만들 때만 적용).
        alive = {id(cd._occ) for cd in self._cards}
        want = [o for o in self._occ[:boundary]
                if not o.get("shadowed") and (id(o) in alive or self._occ_matches_filter(o))]
        keep = {id(o) for o in want}

        # ① 제거 먼저 — 그래야 아래 삽입 위치(=self._cards 내 순번)가 레이아웃 순번과 같다.
        for cd in [c for c in self._cards if id(c._occ) not in keep]:
            self._cards.remove(cd)
            cd.hide()                # 유령 창 방지 — _rebuild_cards 주석 참조
            cd.setParent(None)
            cd.deleteLater()

        # ② 빠진 자리에 새 카드 삽입(양쪽 다 등장 순서라 한 번 훑기로 맞춰진다).
        at = 0
        for o in want:
            if at < len(self._cards) and self._cards[at]._occ is o:
                at += 1
                continue
            card = self._create_card(o, o["uid"])
            self._scroll_layout.insertWidget(at, card)
            self._cards.insert(at, card)
            at += 1

        # ③ 겹침 재판정으로 다른 그룹의 반복 번호가 달라졌을 수 있다 — 텍스트가 실제로
        #    바뀐 라벨만 갱신한다(setText는 레이아웃을 무효화하므로 무조건 호출 금지).
        for cd in self._cards:
            self._sync_rep_label(cd)
        self._schedule_prefetch()

    def _mark_active_occ(self, active_occ):
        """미리보기 하이라이트의 '활성' 등장을 갱신 — 카드 재칠·미리보기 재렌더보다
        먼저 호출해야 새 카드/HTML이 활성 상태로 그려진다(재렌더 2회를 피한다).
        식별자는 uid라 목록이 재정렬돼도 다시 잡을 필요가 없다."""
        if active_occ is None:
            return
        self._active_occ_id = active_occ["uid"]

    def _unify_members(self, c: dict) -> list:
        """같은 낱말(공백 제거 키)의 통일 카드 — **낱말 하나 = 결정 하나**(c 포함, 목록 순).

        ★3형태 변이('주거상향주민'·'주거상향 주민' → '주거 상향 주민')는 카드가 여러 장이라도
          문서 전체 표기는 하나만 고를 수 있다. 예전엔 카드 한 장의 (원문, 교정) 쌍만 뒤집어서
          ① 첫 카드를 거절(=붙임으로 통일)해도 형제 카드는 옛 다수형을 향한 채 대기로 남았고
          ② 형제까지 거절하면 **원문이 같은 반대 카드가 하나 더** 생겨 그 등장이 전부 가려진 채
          혼재가 조용히 남았다(2026-10-19 실측 · 코퍼스 27낱말). 카드는 그대로 다 보이고(사용자
          지시 — 카드는 교정자에게 모두 제시한다) 결정만 낱말 단위로 묶는다.
        ⚠ 이음매 그룹 카드는 뺀다 — 형제 중 하나가 그룹이면 이음매 패스가 형제를 모두 같은
          그룹에 넣으므로(junction_pass ④-2) 그쪽 경로(_junction_dialog)가 맡는다.
        """
        key = (c.get("original") or "").replace(" ", "")
        out = [x for x in self._corrections
               if (x.get("original") or "").replace(" ", "") == key
               and not x.get("junction_group") and self._flip_info(x)[0]]
        if not any(x is c for x in out):
            out.insert(0, c)
        return out

    @staticmethod
    def _unify_forms(members: list) -> list:
        """이 낱말이 문서에 가진 표기들(등장 순 아님 — 카드 순). 처음 제안값(_unify_base)도 포함한다
        — 교정값을 다른 표기로 고쳐 쓴 뒤에도 원래 다수형을 잃지 않기 위해서다."""
        forms = []
        for x in members:
            forms += [x.get("original", ""), x.get("corrected", ""),
                      (x.get("_unify_base") or ("",))[0]]
        return [f for f in dict.fromkeys(forms) if f]

    def _unify_hold(self, c: dict, target: str, active_occ=None, members=None):
        """통일이 건드리지 않는 개별(이 곳만) 등장 — (그대로 두는 곳 수, 통일에서 빼는 카드들).

        · 개별 등장의 **상태**는 바꾸지 않는다. 결과가 실제로 달라지는 곳만 센다(이미 목표
          상태인 개별 등장은 안내할 것이 없다).
        · 교정값(corrected)은 카드의 **모든 등장이 공유**한다. '이 곳만 수락'한 자리가 있는
          카드의 값을 바꾸면 사용자가 수락한 표기가 몰래 달라지므로 그 카드는 통째로 뺀다
          (`_edited` 카드를 건너뛰는 것과 같은 처리). 값이 바뀌는 건 3형태 이상 낱말의 형제
          카드뿐이다 — 누른 카드 자신은 수락이면 값 그대로, 거절이면 원문=목표라 값을 안 바꾼다.
        active_occ: 지금 누른 등장 — 이 결정으로 고정이 풀리므로 개별로 치지 않는다.
        """
        members = members if members is not None else self._unify_members(c)
        kept, held = 0, []
        for x in members:
            if x.get("_edited") and x is not c:
                continue
            solos = [o for o in self._occ
                     if o["c"] is x and o.get("solo") and o is not active_occ
                     and not o.get("shadowed")]
            if not solos:
                continue
            if x.get("original") == target:
                want = "rejected"
            elif x.get("corrected") != target and any(
                    o["status"] == "accepted" for o in solos):
                held.append(x)
                continue
            else:
                want = "accepted"
            kept += sum(1 for o in solos if o["status"] != want)
        return kept, held

    def _unify_plan(self, c: dict, target: str, active_occ=None) -> list:
        """낱말 전체를 target으로 통일하면 바뀌는 표기 — [(표기, 곳 수)](target 제외).
        개별(이 곳만) 등장과 통일에서 빠지는 카드(_unify_hold)는 세지 않는다."""
        members = self._unify_members(c)
        _kept, held = self._unify_hold(c, target, active_occ, members)
        out = []
        for f in self._unify_forms(members):
            if f == target:
                continue
            card = next((x for x in members if x.get("original") == f), None)
            if card is not None and any(card is h for h in held):
                continue
            n = (sum(1 for o in self._occ if o["c"] is card and not o.get("shadowed")
                     and (not o.get("solo") or o is active_occ))
                 if card is not None else self._count_substring(f))
            if n:
                out.append((f, n))
        return out

    def _apply_unify(self, c: dict, target: str, active_occ=None) -> bool:
        """낱말 전체를 target 표기로 통일 — 같은 낱말의 통일 카드 전부를 한 번에 정한다.

          · 원문이 target인 카드 → 거절(그 표기는 이미 목표다)
          · 나머지 카드 → 교정값을 target으로 맞추고 수락(처음 제안과 같아지면 원래 사유로 복귀)
          · 카드가 없는 표기(처음 다수형 등)가 문서에 있으면 → '그 표기→target' 교정을 합성·수락
        두 방향(수락=교정 표기로 / 거절=원문 표기로)이 같은 연산이고, 다른 카드에서 다시 고르면
        그 표기로 옮겨 간다(대칭). '표기 일관성 제안' 단계도 이 함수 하나로 뒤집는다.
        반환: 등장이 늘었는가(합성 교정이 새로 생겼는가).

        ⚠ 카드 목록을 재구성하지 않는다(_do_unify 주석). 등장이 늘 때만 _sync_cards.
        ⚠ 사용자가 교정값을 직접 고친 형제 카드(_edited)는 건드리지 않는다.
        ⚠ _build_occurrences 전체 재구성은 다른 카드의 부분 수락/거절(occ 단위) 상태를 지우므로
          쓰지 않는다 — occ 상태를 보존한 채 판정만 다시 돈다.
        ⚠ 개별(이 곳만) 등장은 상태를 바꾸지 않고, 개별 수락 자리가 있어 값을 바꿀 수 없는
          형제 카드는 통째로 건너뛴다(_unify_hold). active_occ의 고정은 여기서 풀린다 —
          Shift 없이 눌러(거절이면 팝업까지 확인해) 일괄 결정을 고른 등장이다.
          그 결과는 `self._unify_last`(그대로 둔 곳 수, 뺀 카드들)에 남긴다(일괄 안내용).
        """
        # 카드 목록이 어디까지 만들어져 있는지 '등장 uid'로 기억 — 아래 재정렬로
        #   인덱스 기준 경계(_loaded_card_count)는 의미를 잃는다.
        prev_last_uid = (self._occ[self._loaded_card_count - 1]["uid"]
                         if 0 < self._loaded_card_count <= len(self._occ) else None)
        if active_occ is not None:
            active_occ["solo"] = False
        members = self._unify_members(c)
        forms = self._unify_forms(members)
        reason = f"띄어쓰기 일관성(사용자 선택) — 문서 전체를 '{target}' 표기로 통일"
        kept, held = self._unify_hold(c, target, members=members)
        held_ids = {id(x) for x in held}
        self._unify_last = (kept, held)

        def _set(x, st):
            x["status"] = st             # 파생값 — 아래 _derive_all이 등장 상태로 다시 정한다
            for o in self._occ:
                if o["c"] is x and not o.get("solo"):
                    o["status"] = st
                    o["auto"] = False
                    o["by_user"] = True

        changed = set()
        for x in members:
            if x.get("_edited") and x is not c:
                continue
            if id(x) in held_ids:
                continue
            if x.get("original") == target:
                _set(x, "rejected")
                continue
            base = x.setdefault("_unify_base", (x.get("corrected", ""), x.get("reason", "")))
            want, why = base if target == base[0] else (target, reason)
            if x.get("corrected") != want:
                x["corrected"], x["reason"] = want, why
                x.pop("_compose_base", None)       # 겹침 합성은 새 값에서 다시 계산한다
                changed.add(id(x))
                for o in self._occ:
                    if o["c"] is x:
                        o.pop("_stem_done", None)  # 어절 경계 판정은 교정값에 의존한다
            _set(x, "accepted")

        # 카드가 없는 표기 → 합성. ⚠ 원문이 같은 카드가 이미 있으면(다른 종류의 카드라도) 만들지
        #   않는다 — 원문이 같은 카드 두 장은 한 장의 등장을 전부 가린다(그게 바로 위 ②의 사고였다).
        grew = False
        taken = {x.get("original") for x in self._corrections}
        for f in forms:
            if f == target or f in taken:
                continue
            positions, start = [], 0
            while self._full_text:
                i = self._full_text.find(f, start)
                if i < 0:
                    break
                positions.append(i)
                start = i + len(f)
            if not positions:
                continue
            rev = {
                "original": f, "corrected": target, "reason": "[검수] " + reason,
                "source": c.get("source", "spacing"),
                "color": c.get("color", 0),
                "category": c.get("category") or "띄어쓰기",
                "confidence": "low",
                "status": "accepted",
                "consistency_flip": True,   # 이 카드에서 다시 고르면 다른 표기로 옮겨 간다
                # 가족 근거는 문서 등장 수라 방향을 바꿔도 그대로다 — 물려주지 않으면
                #   사용자가 통일 방향을 바꾼 낱말이 '표기 일관성 제안' 단계에서 사라진다.
                "spacing_family": list(c.get("spacing_family") or ()),
                "_unify_base": (target, "[검수] " + reason),
            }
            self._corrections.append(rev)
            rev_ci = len(self._corrections) - 1
            taken.add(f)
            for k, p in enumerate(positions):
                self._occ.append({
                    "uid": self._new_uid(),
                    "ci": rev_ci, "c": rev, "pos": p, "end": p + len(f),
                    "rep_index": k + 1, "rep_total": len(positions),
                    "status": "accepted", "shadowed": False,
                    "auto": False, "by_user": True,
                })
            grew = True

        # 전역 재정렬·어절경계/겹침 재판정(결정적·멱등) 후 파생값·카드·미리보기 갱신.
        if grew:
            self._ov_pairs = None    # 합성 교정의 등장이 합류했다 — 캐시 무효화
            self._occ.sort(key=lambda o: (o["pos"] is None, o["pos"] or 0))
            self._reindex_occ()
        if grew or changed:
            self._mark_stem_boundary_skips()   # 새 등장·바뀐 교정값만 계산(_stem_done 메모)
            self._resolve_overlaps()
        # ⚠ 활성 등장은 재정렬·합성 등장 합류로 자리가 바뀐다 — 여기서 다시 잡는다.
        self._mark_active_occ(active_occ)
        self._derive_all()
        if changed:
            self._sync_corrected_widgets(changed)
        if grew:
            # 늘어난 등장의 카드만 제자리에 끼워 넣는다(전량 재생성 금지 — _do_unify 주석).
            self._sync_cards(prev_last_uid)
        self._restyle_dirty()
        self._refresh_preview(defer=True)
        self._emit_counts()
        return grew

    # ══════════════════════════════════════════════
    # 표기 일관성 제안(복합명사 가족 정합) 단계
    # ══════════════════════════════════════════════
    # 교정 카드를 전부 결정하고 나면, 같은 부류의 복합명사가 서로 반대로 끝나 있을 수 있다
    #   ('수익 모델'은 띄우고 '사업모델'은 붙임 — 사용자 보고 2026-08-03). 판정은 자동화가
    #   불가능하므로(core/consistency_family.py 헤더 참조) **같은 그리드를 가족 카드로 갈아
    #   끼워 한 계열을 한 번에 결정**하게 한다. 결정 후 원래 교정 그리드로 돌아온다.
    _FAM_STOPS = [(0.0, "#FFC46B"), (0.5, "#FF8FB1"), (1.0, "#A88BFF")]
    _CARD_STOPS = [(0.0, "#A88BFF"), (0.5, "#5BB3FF"), (1.0, "#3DD9D6")]

    def _set_grid_title(self, text: str, stops):
        self._grid_title.setText(text)
        self._grid_title._stops = stops
        self._grid_title.updateGeometry()
        self._grid_title.update()

    def consistency_families(self) -> list:
        """현재 수락 상태 기준 **가족 방향 충돌** 목록(계산만 — 상태를 바꾸지 않는다)."""
        from core import consistency_family as _cf
        return _cf.find_conflicts(self._corrections)

    def in_consistency_mode(self) -> bool:
        return self._fam_mode

    def enter_consistency_mode(self) -> int:
        """그리드를 '표기 일관성 제안'으로 전환. 충돌이 없으면 0을 반환하고 전환하지 않는다.

        ⚠ 카드로 내는 건 갈린 계열뿐이지만 **갈리지 않은 계열까지 들고 있어야** 한다 —
          통일이 그 계열을 깨뜨리지 않는지 검사하는 데 쓴다(consistency_family.plan ②).
        ⚠ 2회차(재검토)로 다시 들어올 수 있다 — 라운드 안에서만 뜻이 있는 상태
          (수락 순서·잠김 되돌리기)는 여기서 **반드시 초기화**한다. 안 하면 지난 라운드의
          순서가 이번 라운드의 주인을 정한다.
        """
        from core import consistency_family as _cf
        all_fams = _cf.analyze(self._corrections)
        fams = [f for f in all_fams if f["split"]]
        if not fams:
            return 0
        for f in fams:
            f["status"] = "pending"
            f["choice"] = f["proposal"]
        # 두 축의 기본 제안을 함께 푼다 — 이웃 계열과 부딪히거나 멀쩡한 계열을 깨는
        #   기본값을 미리 없앤다(2차부터는 보호 가드가 풀려 있어 후자가 실제 피해가 된다).
        _cf.align_proposals(fams, all_fams)
        for f in fams:
            f["choice"] = f["proposal"]
        # 검토 저장(export_state)용 — 이 단계에 들어오기 **직전** 상태. 아래에서 회차가 오르고
        #   가드 기록이 비워지며, 낱말 선택은 '적용'을 누르기 전에도 쌓인다.
        self._fam_resume = {"round": self._fam_round, "decided": dict(self._fam_decided),
                            "word_choices": dict(self._fam_word_choices),
                            "blocked": list(self._fam_blocked),
                            "broken": list(self._fam_broken)}
        self._families = fams
        self._fam_all = all_fams
        # 이미 결정한 계열은 다시 묻지 않는다 — 재검토 버튼이 영원히 n건을 달고 있으면
        #   사용자에겐 '교정이 끝나지 않는' 화면이 된다(사용자 보고 2026-08-04).
        for f in fams:
            if f["key"] in self._fam_decided:
                f["status"] = self._fam_decided[f["key"]]["status"]
                f["choice"] = self._fam_decided[f["key"]]["choice"]
        self._families = fams
        self._fam_all = all_fams
        self._fam_words = self._collect_word_cards()
        self._fam_blocked = []
        self._fam_broken = []
        self._fam_round += 1
        self._fam_mode = True
        self._prefetch_timer.stop()
        self._set_grid_title("표기 일관성 제안", self._FAM_STOPS)
        self._show_chips(False)          # 교정 카드용 집계 칩은 이 단계와 무관
        self._build_family_cards()
        self._card_scroll.verticalScrollBar().setValue(0)
        self._emit_family_counts()
        return len(fams)

    def _collect_word_cards(self) -> list:
        """겹치는 낱말(두 계열이 다르게 요구) → **낱말 카드** 재료. 결정은 여기서만 한다."""
        from core import consistency_family as _cf
        prev = {w["base"]: w.get("choice") for w in getattr(self, "_fam_words", [])}
        out = []
        for w in _cf.contested_words(self._families):
            w["choice"] = self._fam_word_choices.get(w["base"]) or prev.get(w["base"])
            out.append(w)
        return out

    def _build_family_cards(self):
        """계열 카드 + 낱말 카드를 전량 새로 만든다 — 많아야 수십 장이라 점진 로딩이
        필요 없다. 교정 카드용 _rebuild_cards와는 경로가 다르다.

        ⚠ **겹치는 낱말은 계열 카드가 아니라 낱말 카드에서 결정한다**(2026-08-04 재설계).
          예전엔 두 계열 카드에 각각 '눌러 되돌리기'를 달았는데, 서로를 되돌리는 핑퐁이
          되고 사용자가 무엇을 고르는 중인지 알 수 없었다(사용자 보고).
        """
        self._cards = []
        self._fam_cards = []
        self._word_cards = []
        self._loaded_card_count = 0
        self._new_scroll_content()
        plan = self._fam_plan()        # 문서 전체를 한 번 푸는 계산 — 카드마다 부르지 않는다
        for i, w in enumerate(self._fam_words):      # 결정이 먼저 — 계열 카드가 이걸 따른다
            c = self._create_word_card(w, i)
            self._scroll_layout.insertWidget(self._scroll_layout.count() - 1, c)
            self._word_cards.append(c)
        for i, f in enumerate(self._families):
            c = self._create_family_card(f, i, plan)
            self._scroll_layout.insertWidget(self._scroll_layout.count() - 1, c)
            self._fam_cards.append(c)

    def consistency_pending_count(self) -> int:
        """**재검토가 실제로 할 일이 있는** 건수. 0이면 재검토 버튼을 띄우지 않는다.

        세는 것은 둘뿐이다:
          ① 아직 결정하지 않은 계열·낱말(새로 갈린 것 포함)
          ② 직전 적용에서 **계열 보호 가드가 막은 낱말** — 2차는 가드를 풀므로 여기서만
             풀린다. 사용자가 "통일하라"고 했는데 앱이 못 한 것들이라 미완의 일이다.

        ⚠ '아직 갈려 있는 계열'을 그대로 세면 안 된다. 사용자가 '그대로 두기'로 결정한
          계열도, 두 축을 동시에 만족시킬 수 없어 남은 계열도 영원히 남으므로 **무엇을
          골라도 재검토 (n건)이 사라지지 않는다** — 교정이 끝나지 않는 화면이 된다
          (사용자 보고 2026-08-04). 결정 기록은 `_fam_decided`, 가드 기록은 `_fam_blocked`.
        ⚠ 2차는 가드가 풀려 ②가 반드시 0이 되므로 이 계산은 **반드시 종료된다**(3차 없음,
          새로 갈린 계열이 사용자 결정으로 생겼을 때만 한 번 더 나온다).
        """
        from core import consistency_family as _cf
        fams = [f for f in _cf.analyze(self._corrections) if f["split"]]
        for f in fams:
            d = self._fam_decided.get(f["key"]) or {}
            f["status"] = d.get("status", "pending")
            f["choice"] = d.get("choice") or f["proposal"]
        n = sum(1 for f in fams if f["key"] not in self._fam_decided)
        n += sum(1 for w in _cf.contested_words(fams)
                 if w["base"] not in self._fam_word_choices)
        return n + len(getattr(self, "_fam_blocked", []))

    def get_consistency_broken(self) -> list:
        """직전 `apply_consistency()`에서 **사용자가 알고 다른 계열을 가른** 낱말 목록(2차~)."""
        return list(getattr(self, "_fam_broken", []))

    def consistency_round(self) -> int:
        """지금까지 진행한 표기 일관성 검토 회차(2단계 재검토용)."""
        return getattr(self, "_fam_round", 0)

    def get_consistency_blocked(self) -> list:
        """직전 `apply_consistency()`에서 **다른 계열의 표기를 깨뜨려 손대지 않은** 낱말 목록."""
        return list(getattr(self, "_fam_blocked", []))

    def get_consistency_counts(self):
        """(대기, 결정, 전체) — **계열 카드 + 낱말 카드**를 함께 센다.

        낱말 카드를 빼면 '대기 0'인데 통일이 안 되는 낱말이 남는다(겹치는 낱말은 낱말
        카드에서만 결정된다).
        """
        words = [w for w in getattr(self, "_fam_words", []) if not w.get("resolved")]
        pending = (sum(1 for f in self._families if f["status"] == "pending")
                   + sum(1 for w in words if not w.get("choice")))
        done = (sum(1 for f in self._families if f["status"] in ("accepted", "rejected"))
                + sum(1 for w in words if w.get("choice")))
        return pending, done, len(self._families) + len(words)

    def _emit_family_counts(self):
        self.consistency_counts_changed.emit(*self.get_consistency_counts())

    def apply_consistency(self) -> int:
        """수락된 가족을 선택 방향으로 통일하고 교정 그리드로 복귀. 뒤집은 낱말 수 반환.

        실제 뒤집기는 기존 `_apply_unify`(낱말 전체를 한 표기로 — 형제 카드 포함)를 그대로 쓴다 —
        일관성 카드의 '반대 표기로 통일'과 같은 연산이라 새 경로를 만들지 않는다.
        ⚠ 가족 하나가 낱말 여러 개를 뒤집으므로 낱말마다 카드·미리보기를 다시 그리면
          프리즈가 된다 → `_batch_flip` 가드로 묶고 끝난 뒤 한 번만 재구성한다.
        """
        # ⚠ 낱말 단위 합산은 core 단일 출처(plan) — 한 낱말이 두 축의 계열에 동시에 속하므로
        #   계열마다 그냥 실행하면 ① 같은 방향이면 두 번 뒤집혀 원위치가 되고 ② 반대 방향이면
        #   나중 계열이 앞의 것을 조용히 덮어쓰며 ③ 다른 축에서 멀쩡하던 계열이 갈린다.
        _plan = self._fam_plan()
        jobs = _plan["jobs"]
        self._fam_blocked = sorted(_plan["blocked"])
        self._fam_broken = sorted(_plan["breaks"])   # 2차: 사용자가 알고 가른 계열의 낱말
        # ⚠ 결정한 계열을 **기억**한다 — 재검토가 같은 계열을 다시 묻지 않게 하는 유일한
        #   장치다. 이게 없으면 무엇을 골라도 '재검토 (n건)'이 영원히 남아 사용자에겐
        #   교정이 끝나지 않는 화면이 된다(사용자 보고 2026-08-04).
        for f in self._families:
            if f["status"] in ("accepted", "rejected"):
                self._fam_decided[f["key"]] = {"status": f["status"], "choice": f["choice"]}
        # 그리드를 먼저 교정 카드 모드로 되돌린다 — _apply_unify가 만지는 카드 목록이
        #   가족 카드면 안 되므로, 카드 없는 상태에서 데이터만 바꾸고 마지막에 재구성한다.
        self._fam_mode = False
        self._families = []
        self._fam_all = []
        self._fam_words = []
        self._word_cards = []
        self._fam_cards = []
        self._cards = []
        self._loaded_card_count = 0
        self._new_scroll_content()
        self._batch_flip = True
        kept_all, held_all = 0, []
        try:
            for act, ci, orig, corr in jobs:
                if not (0 <= ci < len(self._corrections)):
                    continue
                # flip = 그 카드의 원문 표기로, accept = 그 카드의 교정 표기로 낱말 전체를 통일.
                self._apply_unify(self._corrections[ci], orig if act == "flip" else corr)
                # 개별(이 곳만) 등장은 통일이 건드리지 않았다 — 조용히 넘기지 않고 모아 알린다.
                kept, held = self._unify_last
                kept_all += kept
                held_all += [x for x in held if not any(x is h for h in held_all)]
        finally:
            self._batch_flip = False
        self._set_grid_title("교정 제안", self._CARD_STOPS)
        self._show_chips(True)
        self._rebuild_cards()
        self._refresh_preview()
        self._emit_counts()
        if kept_all or held_all:
            self._toast("표기 일관성 제안을 적용했습니다." + self._solo_note(kept_all, held_all),
                        title="이 곳만 처리한 카드")
        return len(jobs)

    # ── 가족 카드 ──────────────────────────────────
    def _fam_dir_label(self, direction: str) -> str:
        return "띄어쓰기" if direction == "spaced" else "붙여쓰기"

    def _fam_card_shell(self, obj: str, chip_text: str, title: str):
        """계열/낱말 카드 공통 껍데기 — (카드, 세로 레이아웃, 머리 QHBox)."""
        pal = current_palette()
        card = QFrame()
        card.setObjectName(obj)
        card.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        cl = QVBoxLayout(card)
        cl.setSpacing(9)
        cl.setContentsMargins(14, 12, 14, 14)
        top = QHBoxLayout()
        top.setSpacing(6)
        chip = label(chip_text)
        chip.setStyleSheet(_pill_qss(pal, "review"))
        top.addWidget(chip)
        t = label(title)
        t.setStyleSheet(f"color: {pal['text_muted']}; font-size: 11px; border: none; "
                        f"background: transparent;")
        top.addWidget(t)
        top.addStretch()
        cl.addLayout(top)
        return card, cl, top

    def _dir_button(self, text: str) -> QPushButton:
        b = QPushButton(text)
        b.setCursor(Qt.PointingHandCursor)
        return b

    def _style_dir_button(self, b: QPushButton, on: bool):
        pal = current_palette()
        b.setStyleSheet(
            f"QPushButton {{ padding: 5px 12px; border-radius: 12px; font-size: 11px; "
            f"font-weight: {'700' if on else '400'}; "
            f"color: {pal['accent_fg'] if on else pal['text_muted']}; "
            f"background: {pal['accent'] if on else pal['surface']}; "
            f"border: 1px solid {pal['accent'] if on else pal['border_strong']}; }}")

    def _note_label(self, cl: QVBoxLayout):
        """카드 폭 **전체**를 쓰는 안내 줄. 좁은 오른쪽 칸에 긴 문장을 넣으면 줄바꿈이
        레이아웃 높이에 반영되지 않아 **글자가 잘리고 윗줄을 덮는다**(사용자 보고
        2026-08-04 스크린샷). 긴 설명은 반드시 이 줄로 내린다."""
        lb = sub_label("", wrap=True)
        lb.setTextFormat(Qt.PlainText)
        cl.addWidget(lb)
        return lb

    # ── 낱말 카드(두 계열이 겹치는 낱말) ─────────────
    def _create_word_card(self, w: dict, idx: int) -> QFrame:
        """겹치는 낱말 1개 = 카드 1장. 표기 두 개 중 하나를 고르면 **그것으로 끝난다**."""
        from core import consistency_family as _cfam
        pal = current_palette()
        card, cl, _top = self._fam_card_shell(
            f"wordcard_{idx}", "낱말 결정", "두 계열이 서로 다른 표기를 요구합니다")

        head = label(_soft_breakable(f"‘{w['spaced']}’ · ‘{w['joined']}’"))
        head.setTextFormat(Qt.PlainText)
        head.setWordWrap(True)
        head.setStyleSheet(f"color: {pal['text']}; font-weight: 700; border: none; "
                           f"background: transparent;")
        cl.addWidget(head)

        seg = QHBoxLayout()
        seg.setSpacing(6)
        card._opt_btns = {}
        for d in ("spaced", "joined"):
            fams = w["by"].get(d) or []
            b = self._dir_button(
                f"{_cfam.unified_form(w['member'], d)}"
                f"   {w['n_spaced'] if d == 'spaced' else w['n_joined']}회")
            b.setToolTip("이 표기를 요구하는 계열: "
                         + ", ".join(f"‘{_cfam.family_label(f)}’" for f in fams))
            b.clicked.connect(lambda _e, ww=w, dd=d: self._set_word_choice(ww, dd))
            card._opt_btns[d] = b
            seg.addWidget(b)
        seg.addStretch()
        cl.addLayout(seg)

        card._word = w
        card._note = self._note_label(cl)
        self._style_word_card(card)
        return card

    def _set_word_choice(self, w: dict, direction: str):
        w["choice"] = direction
        self._fam_word_choices[w["base"]] = direction
        for c in self._word_cards:
            if getattr(c, "_word", None) is w:
                self._style_word_card(c)
        self._restyle_all_families()      # 계열 카드의 그 낱말 행이 확정으로 바뀐다
        self._emit_family_counts()

    def _style_word_card(self, card: QFrame):
        from core import consistency_family as _cfam
        pal = current_palette()
        w = card._word
        for d, b in card._opt_btns.items():
            self._style_dir_button(b, w.get("choice") == d)
        if w.get("resolved") and not w.get("choice"):
            # 계열 쪽 방향을 바꿔 겹침이 사라졌다 — 카드를 지우면 무슨 일이 일어났는지
            #   알 수 없으므로 남겨 두고 '해소'로 표시한다(대기로도 세지 않는다).
            card._note.setText("두 계열이 같은 표기가 되어 결정할 것이 없어졌습니다")
            tone, bg, bd = pal["text_muted"], pal["surface"], pal["border"]
        elif w.get("choice"):
            card._note.setText(
                f"결정 · 문서 전체를 ‘{_cfam.unified_form(w['member'], w['choice'])}’로 씁니다")
            tone, bg, bd = pal["text_sub"], pal["success_bg"], pal["success"]
        else:
            names = " / ".join(
                f"‘{_cfam.family_label(f)}’ 계열은 {self._fam_dir_label(d)}"
                for d, fs in sorted(w["by"].items()) for f in fs)
            card._note.setText(f"{names}. 위에서 쓸 표기를 고르세요.")
            tone, bg, bd = pal["text_muted"], pal["surface"], pal.get(
                "warning_border", pal["warning"])
        card._note.setStyleSheet(
            f"color: {tone}; border: none; background: transparent; font-size: 12px;")
        card.setStyleSheet(
            f"QFrame#{card.objectName()} {{ background: {bg}; border: 1px solid {bd}; "
            f"border-radius: 8px; }}")

    # ── 계열 카드 ──────────────────────────────────
    def _create_family_card(self, fam: dict, idx: int, plan: dict = None) -> QFrame:
        from core import consistency_family as _cfam
        pal = current_palette()
        # 계열 표기는 축까지 보여야 뜻이 통한다 — 꼬리 '…정책' / 머리 '지원…'
        #   (같은 낱말이 두 축의 키가 될 수 있다). 라벨 조립은 core 단일 출처.
        card, cl, top = self._fam_card_shell(
            f"famcard_{idx}", "표기 일관성",
            f"‘{_cfam.family_label(fam)}’ 계열 · 낱말 {len(fam['members'])}종")
        accept_btn = IconButton("check", size=15, role="text_dim")
        reject_btn = IconButton("x", size=15, role="text_dim")
        accept_btn.setToolTip("고른 표기로 이 계열을 통일합니다.")
        reject_btn.setToolTip("통일하지 않고 원고 표기를 그대로 둡니다(정당한 구분).")
        accept_btn.clicked.connect(lambda _e, f=fam: self._set_family_status(f, "accepted"))
        reject_btn.clicked.connect(lambda _e, f=fam: self._set_family_status(f, "rejected"))
        top.addWidget(accept_btn)
        top.addWidget(reject_btn)

        # 지금 이 카드가 무슨 상태인지 **글자로** 말한다 — 색·아이콘만으로는 무엇을 골랐는지
        #   알 수 없다는 보고(2026-08-04).
        state = label("")
        state.setStyleSheet("border: none; background: transparent; font-size: 12px;")
        cl.addWidget(state)

        # 방향 토글 — 통일 방향은 옳고 그름이 아니라 **편집 선택**이다. 어느 쪽이 문서 다수인지
        #   버튼에 등장 수를 박아 둔다('뭐가 다수인지 모르겠다' 보고).
        seg = QHBoxLayout()
        seg.setSpacing(6)
        card._dir_btns = {}
        for d in ("spaced", "joined"):
            n = fam["n_spaced"] if d == "spaced" else fam["n_joined"]
            top_n = max(fam["n_spaced"], fam["n_joined"])
            b = self._dir_button(f"{self._fam_dir_label(d)}   {n}회"
                                 + ("  다수" if n == top_n and n else ""))
            b.clicked.connect(lambda _e, f=fam, dd=d: self._set_family_choice(f, dd))
            card._dir_btns[d] = b
            seg.addWidget(b)
        seg.addStretch()
        cl.addLayout(seg)

        inner = QFrame()
        inner.setObjectName(f"faminner_{idx}")
        inner.setStyleSheet(
            f"QFrame#faminner_{idx} {{ background: {pal['surface']}; "
            f"border: 1px solid {pal['border']}; border-radius: 6px; }}")
        il = QVBoxLayout(inner)
        il.setContentsMargins(12, 10, 12, 10)
        il.setSpacing(7)
        card._member_rows = []
        for k, m in enumerate(fam["members"]):
            if k:
                ln = QFrame()
                ln.setFixedHeight(1)
                ln.setStyleSheet(f"background: {pal['border']}; border: none;")
                il.addWidget(ln)
            box = QVBoxLayout()
            box.setSpacing(2)
            row = QHBoxLayout()
            row.setSpacing(8)
            cur = label(_soft_breakable(_cfam.current_label(m)))
            cur.setTextFormat(Qt.PlainText)
            cur.setWordWrap(True)
            cur.setStyleSheet(
                f"border: none; color: {pal['text_sub']}; background: transparent;")
            arrow = label("→")
            arrow.setStyleSheet(
                f"color: {pal['text_muted']}; border: none; background: transparent;")
            nxt = label("")
            nxt.setTextFormat(Qt.PlainText)
            nxt.setWordWrap(True)
            row.addWidget(cur, 1)
            row.addWidget(arrow)
            row.addWidget(nxt, 1)
            box.addLayout(row)
            # 낱말별 근거·안내는 **행 전체 폭**을 쓰는 아랫줄에 — 좁은 칸에 넣으면 잘린다.
            note = sub_label("", wrap=True)
            note.setTextFormat(Qt.PlainText)
            box.addWidget(note)
            il.addLayout(box)
            card._member_rows.append((m, nxt, note))
        cl.addWidget(inner)

        card._fam = fam
        card._accept_btn = accept_btn
        card._reject_btn = reject_btn
        card._state_lbl = state
        self._style_family_card(card, plan)
        return card

    def _fam_plan(self) -> dict:
        """지금 결정 상태로 통일하면 어떻게 되는가(core 단일 출처).

        ⚠ **2차 재검토부터는 계열 보호 가드를 푼다**(`allow_break`). 1차 뒤 남은 갈림은
          거의 다 '다른 축 계열이 그 낱말을 붙잡고 있어서'라, 가드를 그대로 두면 2차에서
          아무것도 못 움직인다(실측 3원고 모두 조정 0~1건). 대신 어떤 계열이 갈리게 되는지
          카드에 보여 주고 사용자가 고르게 한다.
        """
        from core import consistency_family as _cf
        return _cf.plan(self._families, getattr(self, "_fam_all", None),
                        dict(getattr(self, "_fam_word_choices", {})),
                        allow_break=self.consistency_round() >= 2)

    def _restyle_family_related(self, fam: dict):
        """`fam`과 **낱말을 공유하는** 계열 카드까지 다시 그린다.

        한 낱말은 꼬리·머리 두 계열에 동시에 속하므로('지원정책' = '…정책' ∩ '지원…'),
        이 카드의 결정이 **다른 카드의 표시**를 바꾼다(그쪽에서 그 낱말이 제외된다).
        전량 재스타일은 계열이 수십 장이라 낭비 — 겹치는 것만 다시 그린다.
        ⚠ `plan()`은 문서 전체를 한 번 푸는 계산이라 **카드마다 다시 부르지 않는다**.
        """
        plan = self._fam_plan()
        bases = {m["base"] for m in fam["members"]}
        for c in self._fam_cards:
            f = getattr(c, "_fam", None)
            if f is fam or (f and any(m["base"] in bases for m in f["members"])):
                self._style_family_card(c, plan)

    def _restyle_all_families(self):
        plan = self._fam_plan()
        for c in self._fam_cards:
            self._style_family_card(c, plan)

    def _refresh_word_cards(self):
        """계열 결정이 바뀌면 **겹치는 낱말 목록 자체가** 달라진다 — 새로 생긴 겹침은
        카드를 끼워 넣고, 없어진 겹침은 '해소됨'으로 남긴다.

        ⚠ 그리드를 통째로 다시 만들지 않는다(보고 있던 위치가 튄다). 사라진 카드를 지우지도
          않는다 — 방금까지 있던 카드가 소리 없이 없어지면 무슨 일이 일어났는지 알 수 없다.
        """
        live = {w["base"]: w for w in self._collect_word_cards()}
        have = {c._word["base"] for c in self._word_cards}
        for b, w in live.items():
            if b in have:
                continue
            w["choice"] = self._fam_word_choices.get(b)
            self._fam_words.append(w)
            c = self._create_word_card(w, len(self._word_cards))
            self._scroll_layout.insertWidget(len(self._word_cards), c)
            self._word_cards.append(c)
        for c in self._word_cards:
            w = c._word
            w["resolved"] = w["base"] not in live
            if not w["resolved"]:
                w["by"] = live[w["base"]]["by"]      # 어느 계열이 무엇을 요구하는지 갱신
            self._style_word_card(c)

    def _set_family_choice(self, fam: dict, direction: str):
        fam["choice"] = direction
        self._restyle_family_related(fam)
        self._refresh_word_cards()

    def _set_family_status(self, fam: dict, status: str):
        fam["status"] = "pending" if fam["status"] == status else status
        self._restyle_family_related(fam)
        self._refresh_word_cards()
        self._emit_family_counts()

    def _style_family_card(self, card: QFrame, plan: dict = None):
        from core import consistency_family as _cf
        pal = current_palette()
        fam = card._fam
        if plan is None:
            plan = self._fam_plan()
        st, choice = fam["status"], fam["choice"]
        acc, rej = st == "accepted", st == "rejected"

        def set_btn(btn, is_on, on_bg):
            if is_on:
                btn.setStyleSheet(
                    f"QPushButton {{ background: {on_bg}; border: none; border-radius: 8px; "
                    f"padding: 4px 9px; min-width: 18px; min-height: 16px; }}")
                btn.set_icon_role("accent_fg")
            else:
                btn.setStyleSheet(
                    f"QPushButton {{ background: {pal['surface']}; border: 1px solid "
                    f"{pal['border_strong']}; border-radius: 8px; padding: 4px 9px; "
                    f"min-width: 18px; min-height: 16px; }}")
                btn.set_icon_role("text_dim")

        set_btn(card._accept_btn, acc, pal["success"])
        set_btn(card._reject_btn, rej, pal["error"])

        for d, b in card._dir_btns.items():
            self._style_dir_button(b, d == choice)

        # 낱말 행 — 오른쪽 칸은 **결과 표기 한 덩어리**만, 이유·근거는 아랫줄(전체 폭).
        #   좁은 칸에 문장을 넣으면 줄바꿈 높이가 반영되지 않아 글자가 잘린다(사용자 보고).
        blocked, breaks = plan["blocked"], plan["breaks"]
        # ⚠ 겹침 판정은 **낱말 카드 목록**을 본다(plan["contested"]는 수락된 계열만 본다).
        #   수락 전에도 카드가 이미 떠 있으므로, 그 사실이 계열 카드 행에도 같이 보여야
        #   한다 — 아니면 '이 행은 왜 낱말 카드에도 있지?'가 된다.
        words = {w["base"]: w for w in self._fam_words if not w.get("resolved")}
        broke, n_move, n_word = set(), 0, 0
        for m, lbl, note in card._member_rows:
            b = m["base"]
            ev = f"붙임 {m['n_joined']} · 띄움 {m['n_spaced']}"
            txt, tone, ntxt, ntone = "", pal["text"], ev, pal["text_muted"]
            if b in words:
                # 겹치는 낱말은 이 카드에서 결정하지 않는다 — 위 '낱말 결정' 카드가 유일한
                #   결정 자리다(두 카드가 서로 되돌리는 핑퐁을 없앤 재설계 2026-08-04).
                n_word += 1
                pick = words[b].get("choice")
                txt = _cf.unified_form(m, pick) if pick else "결정 대기"
                tone = pal["text"] if pick else pal["warning"]
                ntxt = f"{ev} · 낱말 결정 카드에서 정함" if pick \
                    else f"{ev} · 위 ‘낱말 결정’ 카드에서 고르세요"
                ntone = pal["text_muted"] if pick else pal["warning"]
            elif acc and b in blocked:
                txt, tone = "그대로", pal["warning"]
                ntxt = f"{ev} · ‘{_cf.family_label(blocked[b])}’ 계열이 갈려 그대로 둠"
                ntone = pal["warning"]
            elif acc and b in breaks:
                broke.add(breaks[b]["key"])
                n_move += 1
                txt = _cf.unified_form(m, choice)
                ntxt = f"{ev} · 바꾸면 ‘{_cf.family_label(breaks[b])}’ 계열이 갈림"
                ntone = pal["warning"]
            elif _cf.action_for(m, choice) is None:
                txt, tone = "그대로", pal["text_muted"]
                ntxt = f"{ev} · 이미 이 표기"
            else:
                n_move += 1
                txt = _cf.unified_form(m, choice)
            lbl.setText(_soft_breakable(txt) if txt != "그대로" else txt)
            lbl.setStyleSheet(f"border: none; color: {tone}; font-weight: bold; "
                              f"background: transparent;")
            note.setText(ntxt)
            note.setStyleSheet(f"border: none; color: {ntone}; background: transparent; "
                               f"font-size: 11px;")

        # 상태 줄 — '내가 뭘 골랐는지'를 색이 아니라 **글자로** 말한다(사용자 보고).
        if acc:
            msg = f"✓ ‘{self._fam_dir_label(choice)}’로 통일 · 바꿀 낱말 {n_move}개"
            if n_word:
                msg += f" · 낱말 카드에서 결정 {n_word}개"
            if broke:
                msg += f" · ⚠ 다른 계열 {len(broke)}개가 갈립니다"
            tone = pal["warning"] if broke else pal["success"]
        elif rej:
            msg, tone = "✕ 통일하지 않고 원고 표기를 그대로 둡니다", pal["error"]
        else:
            msg = "아직 결정하지 않았습니다 — 표기를 고르고 ✓ 또는 ✕ 를 누르세요"
            tone = pal["text_muted"]
        card._state_lbl.setText(msg)
        card._state_lbl.setWordWrap(True)
        card._state_lbl.setStyleSheet(
            f"border: none; background: transparent; font-size: 12px; color: {tone}; "
            f"font-weight: {'700' if (acc or rej) else '400'};")

        bg, border = pal["surface"], pal["border"]
        if acc:
            bg, border = pal["success_bg"], pal["success"]
        elif rej:
            bg, border = pal["error_bg"], pal["error"]
        else:
            border = pal.get("warning_border", pal["warning"])
        card.setStyleSheet(
            f"QFrame#{card.objectName()} {{ background: {bg}; border: 1px solid {border}; "
            f"border-radius: 8px; }}")

    # ══════════════════════════════════════════════
    # 미리보기
    # ══════════════════════════════════════════════
    def _refresh_preview(self, keep_scroll: bool = True, defer: bool = False):
        """원문·교정문 미리보기 재렌더.

        ⚠ setHtml은 문서를 통째로 갈아끼우므로 QTextBrowser 스크롤이 **0으로 리셋**된다
        — 카드 하나 수락했을 뿐인데 읽던 위치가 맨 위로 튀어 오른다(사용자 보고
        2026-07-21). 새 문서를 여는 load()만 맨 위에서 시작하고, 그 외에는 위치를 지킨다.
        복원은 즉시 한 번 + 다음 틱 한 번(문서 레이아웃이 끝나야 스크롤 최대값이 확정).

        defer=True면 _PREVIEW_DEBOUNCE_MS 뒤에 한 번만 그린다(연타는 마지막 것으로 병합).
        카드 수락/거절처럼 **연달아 일어나는** 조작에서 쓴다 — 하이라이트 색이 한 박자
        늦게 따라올 뿐이고, 그 대신 클릭마다 문서를 다시 조판하는 수백 ms가 사라진다.
        앵커(c{uid})는 등장이 늘어도 그대로라, 병합 대기 중인 문서로도 위치 이동은 맞는다.
        """
        if defer:
            self._preview_timer.start(self._PREVIEW_DEBOUNCE_MS)   # 재시작 = 병합
            return
        self._preview_timer.stop()
        src_sb = self._source_view.verticalScrollBar()
        prv_sb = self._preview.verticalScrollBar()
        keep = (src_sb.value(), prv_sb.value()) if keep_scroll else None
        sync = getattr(self, "_scroll_sync", None)
        if sync:
            sync.suspend()      # 복원 중 두 뷰가 서로를 밀지 않게
        if not self._full_text:
            self._source_view.setHtml(self._render_fallback(original=True))
            self._preview.setHtml(self._render_fallback(original=False))
        else:
            self._source_view.setHtml(self._render_with_text(original=True))
            self._preview.setHtml(self._render_with_text(original=False))
        # ⚠ setHtml은 ExtraSelection(검색 형광펜)도 함께 지우고, 문서가 새로 짜였으니
        #   옛 위치는 무효다 — 질의가 살아 있으면 다시 찾아 칠한다(현재 위치는 유지).
        if self._search_query:
            self._run_search(keep_index=True)
        if keep is None:
            if sync:
                sync.resume()
            return

        def restore():
            src_sb.setValue(min(keep[0], src_sb.maximum()))
            prv_sb.setValue(min(keep[1], prv_sb.maximum()))
            if sync:
                sync.resume()
        restore()
        QTimer.singleShot(0, restore)

    def _hl_colors(self):
        pal = current_palette()
        return {
            "pending":        ("transparent", pal["accent"], "600"),
            "pending_active": (pal["accent"], pal["accent_fg"], "700"),
            "accepted":       (pal["success_bg"], pal["success"], "600"),
            "accepted_active":(pal["success"], pal["accent_fg"], "700"),
            "rejected":       (pal["error_bg"], pal["error"], "600"),
            "rejected_active":(pal["error"], pal["accent_fg"], "700"),
        }

    def _render_with_text(self, original: bool) -> str:
        text = self._full_text
        items = [o for o in self._occ
                 if o["pos"] is not None and not o.get("shadowed")]
        items.sort(key=lambda o: (-(o["end"] - o["pos"]), o["pos"]))
        chosen = []
        occupied = _Occupancy(len(text))
        for o in items:
            s, e = o["pos"], o["end"]
            if occupied.hits(s, e):
                continue
            chosen.append(o)
            occupied.take(s, e)
        chosen.sort(key=lambda o: o["pos"])

        ctx = {"chosen": chosen, "starts": [o["pos"] for o in chosen],
               "hl": self._hl_colors(), "active": self._active_occ_id, "original": original}
        parts, cursor = [], 0
        tables = self._drawable_tables(chosen, ctx["starts"])
        for t in tables:
            # 표 앞뒤의 줄바꿈은 걷는다 — 표가 블록이라 그 줄바꿈은 빈 줄만 만든다(글자는 아니다).
            parts.append(self._render_span(cursor, t["start"], ctx, trim_tail=True,
                                           trim_head=cursor > 0))
            parts.append(self._render_table(t, ctx))
            cursor = t["end"]
        parts.append(self._render_span(cursor, len(text), ctx, trim_head=bool(tables)))
        return (f'<div style="{self._body_style()}">{"".join(parts)}</div>')

    def _occ_html(self, o, ctx) -> str:
        """강조 하나(등장) — 앵커 id = 등장 uid(목록 인덱스가 아니다)."""
        text, hl = self._full_text, ctx["hl"]
        i = o["uid"]
        s, e = o["pos"], o["end"]
        is_active = (i == ctx["active"])
        st = o["status"]
        if st == "accepted":
            bg, fg, weight = hl["accepted_active"] if is_active else hl["accepted"]
            shown_text = (html.escape(o["c"].get("corrected", "")) if not ctx["original"]
                          else self._escape_text(text[s:e]))
        elif st == "rejected":
            bg, fg, weight = hl["rejected_active"] if is_active else hl["rejected"]
            shown_text = self._escape_text(text[s:e])
        else:
            bg, fg, weight = hl["pending_active"] if is_active else hl["pending"]
            shown_text = self._escape_text(text[s:e])
        return (f'<a name="c{i}" href="cid:{i}" style="text-decoration:none;">'
                f'<span style="background:{bg}; padding:1px 4px; '
                f'border-radius:4px; color:{fg}; font-weight:{weight};">'
                f'{shown_text}</span></a>')

    def _render_span(self, a: int, b: int, ctx, trim_head=False, trim_tail=False,
                     compact=False) -> str:
        """본문 [a, b) — 비강조 글과 강조(등장)를 차례로. 강조는 구간 안에 통째로 든 것만 온다
        (표 칸 경계를 넘는 강조가 있는 표는 `_drawable_tables`가 줄 글로 돌린다).

        trim_head/trim_tail: 구간 머리·꼬리의 공백(줄바꿈)을 **표시에서만** 걷는다 — 강조 안으로는
        들어가지 않는다. compact: 표 칸 안 — 문단 경계(빈 줄)를 한 줄바꿈으로 좁힌다.
        """
        text, chosen, starts = self._full_text, ctx["chosen"], ctx["starts"]
        lo = bisect.bisect_left(starts, a)
        hi = bisect.bisect_left(starts, b)
        occs = chosen[lo:hi]
        if trim_head:
            stop = occs[0]["pos"] if occs else b
            while a < stop and text[a].isspace():
                a += 1
        if trim_tail:
            stop = occs[-1]["end"] if occs else a
            while b > stop and text[b - 1].isspace():
                b -= 1
        parts, cursor = [], a
        for o in occs:
            s = o["pos"]
            if cursor < s:
                parts.append(self._escape_body(text[cursor:s], cursor))
            parts.append(self._occ_html(o, ctx))
            cursor = o["end"]
        if cursor < b:
            parts.append(self._escape_body(text[cursor:b], cursor))
        out = "".join(parts)
        return _BR_PAIR.sub("<br>", out) if compact else out

    def _drawable_tables(self, chosen, starts):
        """이번 렌더에서 **표로** 그릴 표(core/hwp_tables 배치 — 표시 전용).

        강조(등장) 하나가 표 경계나 칸 경계를 가로지르면 그 표는 예전처럼 줄 글로 그린다 —
        강조를 쪼개면 앵커·수락 표시가 둘로 갈린다. 등장·카드·오프셋은 표와 무관하다.
        """
        if not self._tables:
            return []
        out = []
        for t in self._tables:
            ok = True
            k = bisect.bisect_left(starts, t["start"])
            if k > 0 and chosen[k - 1]["end"] > t["start"]:
                ok = False              # 표 머리를 가로지르는 강조
            cells = t["cells"]
            cstarts = [c["start"] for c in cells]
            while ok and k < len(chosen) and chosen[k]["pos"] < t["end"]:
                o = chosen[k]
                j = bisect.bisect_right(cstarts, o["pos"]) - 1
                while j > 0 and cells[j]["start"] == cells[j]["end"]:
                    j -= 1              # 빈 칸(경계가 같은 칸)은 건너뛴다
                if j < 0 or o["end"] > cells[j]["end"] or o["end"] > t["end"]:
                    ok = False
                k += 1
            if ok:
                out.append(t)
        return out

    def _render_table(self, t, ctx) -> str:
        """표 하나 — 셀 구성(행·열·병합)만 살린다. 표선은 본문 글자색 1px 실선, 음영·글자 모양은
        재현하지 않는다(사용자 결정 2026-12-06: '셀 구성만, 검은 선으로')."""
        pal = current_palette()
        line = pal["text"]
        td = f"border:1px solid {line}; padding:2px 6px; vertical-align:top;"
        # 칸 안 글 — 조금 작게·촘촘하게. 줄 간격은 글꼴 자연 높이의 비율이다(명조는 자연 높이가 이미
        #   커서 150%면 본문만큼 벌어진다 — 실측). 표 칸 블록은 바깥 div의 줄 간격을 물려받지 않는다.
        inner = "margin:0; line-height:120%; font-size:13px;"
        anchored, covered = {}, set()
        for c in t["cells"]:
            anchored[(c["r"], c["c"])] = c
            for r in range(c["r"], c["r"] + c["rs"]):
                for k in range(c["c"], c["c"] + c["cs"]):
                    covered.add((r, k))
        out = [f'<table width="100%" cellspacing="0" cellpadding="4" border="1" '
               f'style="border-collapse:collapse; border-color:{line}; '
               f'margin-top:6px; margin-bottom:6px;">']
        for r in range(t["rows"]):
            out.append("<tr>")
            for k in range(t["cols"]):
                c = anchored.get((r, k))
                if c is not None:
                    span = (f' rowspan="{c["rs"]}"' if c["rs"] > 1 else "") + \
                           (f' colspan="{c["cs"]}"' if c["cs"] > 1 else "")
                    body = self._render_span(c["start"], c["end"], ctx, trim_head=True,
                                             trim_tail=True, compact=True)
                    out.append(f'<td{span} style="{td}"><p style="{inner}">{body}</p></td>')
                elif (r, k) not in covered:
                    out.append(f'<td style="{td}"></td>')   # 격자 빈자리(파일에 칸 없음)
            out.append("</tr>")
        out.append("</table>")
        return "".join(out)

    @staticmethod
    def _body_style() -> str:
        """원문·교정문 **본문 전용** 글꼴 — 명조(본명조).

        출판 원고는 대부분 본문에 명조 계열을 쓴다. 미리보기를 UI 글꼴(고딕)로
        그리면 같은 글을 원고와 다른 인상으로 읽게 되므로 본문만 명조로 돌린다.
        ⚠ 화면의 다른 글자(패널 제목·카드·집계)는 그대로 Pretendard다 — 명조는
        작은 글자·UI 밀도에서 가독성이 떨어진다.
        """
        pal = current_palette()
        return (f"line-height:2.0; font-size:14px; "
                f"font-family:'{SERIF_FAMILY}'; color:{pal['text']};")

    def _render_fallback(self, original: bool) -> str:
        pal = current_palette()
        visible = [o for o in self._occ if not o.get("shadowed")]
        if not visible:
            return (f'<p style="color:{pal["text_muted"]}; font-size:14px;">'
                    '표시할 교정 항목이 없습니다.</p>')
        hl = self._hl_colors()
        parts = []
        for n, o in enumerate(visible):
            if n > 0:
                parts.append(' … ')

            i = o["uid"]
            is_active = (i == self._active_occ_id)
            st = o["status"]
            
            if st == "accepted":
                bg, fg, weight = hl["accepted_active"] if is_active else hl["accepted"]
                shown = o["c"].get("corrected") if not original else o["c"].get("original")
            elif st == "rejected":
                bg, fg, weight = hl["rejected_active"] if is_active else hl["rejected"]
                shown = o["c"].get("original")
            else:
                bg, fg, weight = hl["pending_active"] if is_active else hl["pending"]
                shown = o["c"].get("original")
                
            parts.append(
                f'<a name="c{i}" href="cid:{i}" style="text-decoration:none;">'
                f'<span style="background:{bg}; padding:1px 4px; '
                f'border-radius:4px; color:{fg}; font-weight:{weight};">'
                f'{html.escape(shown or "")}</span></a>')
        return (f'<div style="{self._body_style()}">{"".join(parts)}</div>')

    @staticmethod
    def _escape_text(s: str) -> str:
        return html.escape(s).replace("\n", "<br>")

    def _note_ranges_from_lines(self, footnote_lines):
        """각주 라인 인덱스 → `_full_text` 문자 오프셋 구간 목록.

        ⚠ 인자는 **실제 각주·미주 라인만** 담긴 목록이어야 한다(브리지
        `_classify_footnote_lines`가 `fn`/`en` ctrl로 확정한 것). 예전엔 컨트롤 텍스트
        전부(`note_lines`)를 받아 '문장을 끊은 것만' 골라내는 휴리스틱으로 노이즈를
        걸렀는데, 그 방식은 **글상자·표·목차에도 `[각주]` 표지를 붙였다**(사용자 보고
        2026-07-30 — 실측 1,719줄 중 각주는 3줄). 입력이 정확해졌으므로 휴리스틱은
        **제거**했다. 되살리지 말 것: 진짜 각주를 골라내는 일은 앞단(ctrl 식별)의 몫이다.

        연속된 각주 줄은 **한 구간으로 묶어** 표지를 1개만 붙인다(사이에 낀 빈 줄은
        묶음을 끊지 않는다 — 추출이 각주마다 경계 개행을 넣기 때문).
        """
        if not footnote_lines or not self._full_text:
            return []
        want = set(footnote_lines)
        lines = self._full_text.split("\n")
        starts, pos = [], 0
        for ln in lines:
            starts.append(pos)
            pos += len(ln) + 1        # +1 = 개행

        n_lines = len(lines)

        def is_note(i):
            return i in want and bool(lines[i].strip())

        out, i = [], 0
        while i < n_lines:
            if not is_note(i):
                i += 1
                continue
            run_start = run_end = i
            j = i + 1
            while j < n_lines:
                if is_note(j):
                    run_end = j
                elif lines[j].strip():
                    break                      # 본문 줄 — 묶음 종료
                j += 1
            i = j                              # 다음 탐색은 묶음 뒤부터
            out.append((starts[run_start], starts[run_end] + len(lines[run_end])))
        return out

    def _escape_body(self, s: str, base: int) -> str:
        """비강조 본문 조각을 HTML로 — 각주 구간은 흐리게 + '각주' 표지로 구분한다.

        `base`는 이 조각이 `_full_text`에서 시작하는 오프셋이다(오프셋을 바꾸지 않으므로
        앵커·등장 인덱스에 영향 없음).

        ⚠ `[각주]` 표지는 **구간의 시작(a == ns)에서만** 붙인다. 각주 안에 교정 카드가
        있으면 그 각주가 강조 구간 앞뒤로 쪼개져 이 함수에 여러 번 들어오는데, 조각마다
        표지를 붙이면 한 각주에 표지가 2~3개 달린다(실측: 각주 3개 문서에서 표지 4개).
        """
        if not self._note_ranges or not s:
            return self._escape_text(s)
        pal = current_palette()
        end = base + len(s)
        parts, cur = [], base
        for ns, ne in self._note_ranges:
            if ne <= cur or ns >= end:
                continue
            a, b = max(ns, cur), min(ne, end)
            if a > cur:
                parts.append(self._escape_text(s[cur - base:a - base]))
            if a == ns:
                parts.append(
                    f'<span style="color:{pal["text_muted"]}; font-size:12px;">'
                    f'[각주]&nbsp;</span>')
            parts.append(
                f'<span style="color:{pal["text_muted"]}; font-size:13px;">'
                f'{self._escape_text(s[a - base:b - base])}</span>')
            cur = b
        if cur < end:
            parts.append(self._escape_text(s[cur - base:]))
        return "".join(parts)

    def _on_text_clicked(self, url):
        if url.scheme() == "cid":
            try:
                cid = int(url.path())
                self._scroll_to(cid)
            except ValueError:
                pass

    def _scroll_previews_to(self, cid):
        """원문·교정문 미리보기만 해당 등장 위치로 이동(카드 목록 스크롤은 건드리지 않음).

        ⚠ _refresh_preview(keep_scroll=True)가 예약해 둔 '원위치 복원'보다 **뒤에**
        실행돼야 한다(둘 다 singleShot(0)이면 FIFO라 자연히 뒤). 앞서면 복원이
        앵커 이동을 되돌린다.
        """
        if cid is None:
            return
        sync = getattr(self, "_scroll_sync", None)
        if sync:
            sync.suspend()
        self._source_view.scrollToAnchor(f"c{cid}")
        self._preview.scrollToAnchor(f"c{cid}")
        if sync:
            sync.resume()

    def _scroll_to(self, cid: int):
        """cid = 등장 uid. 아직 카드가 안 만들어진 등장이면 거기까지 채운 뒤 이동한다."""
        self._note_interaction()
        target_idx = self._occ_pos.get(cid)
        if target_idx is not None:
            while (self._loaded_card_count <= target_idx
                   and self._loaded_card_count < len(self._occ)):
                self._load_more_cards(batch_size=50)

        self._active_occ_id = cid
        self._refresh_preview(defer=True)

        # 활성 표시가 바뀐 카드만 스타일 갱신
        self._restyle_dirty()

        from PySide6.QtCore import QTimer
        def do_scroll():
            self._scroll_previews_to(cid)

            target_card = next((c for c in self._cards if c.property("occ_id") == cid), None)
            if target_card and hasattr(self, "_card_scroll"):
                # ⚠ 방금 만들어진 카드는 pos()가 여러 레이아웃 패스에 걸쳐 확정된다 —
                #   한 번만 읽고 애니메이션을 걸면 중간값으로 튄다(첫 배치를 10장으로
                #   줄이면서 드러난 실버그). _place_card가 정착까지 재조준한다.
                self._place_card(target_card._occ, 0, smooth=True)

        QTimer.singleShot(0, do_scroll)

    # ══════════════════════════════════════════════
    # 카운트 / 일괄
    # ══════════════════════════════════════════════
    def get_counts(self):
        """(대기, 수락, 전체) — 보이는 카드(shadowed 제외) 단위."""
        vis = [o for o in self._occ if not o.get("shadowed")]
        pending = sum(1 for o in vis if o["status"] == "pending")
        accepted = sum(1 for o in vis if o["status"] == "accepted")
        return pending, accepted, len(vis)

    def _emit_counts(self):
        self.counts_changed.emit(*self.get_counts())
        self._update_cat_summary()

    # 카테고리 우선 표시 순서(그 외는 뒤에 임의 순)
    _CAT_ORDER = ("맞춤법", "띄어쓰기", "표준어", "외래어", "규범표기",
                  "어순", "군더더기", "비문", "어휘", "번역투", "검수 필요")

    @staticmethod
    def _fill_chip(c):
        """칩을 셀 폭에 맞춰 균등(1:1:1)하게 늘리고 글자는 가운데 정렬."""
        c.setAlignment(Qt.AlignCenter)
        c.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        return c

    def _make_count_chip(self, text: str, kind: str = "normal", on_click=None):
        """집계용 알약(pill) 칩(라운드풀·색/글자색 통일). on_click 주면 클릭 필터."""
        c = self._fill_chip(label(text))
        c.setStyleSheet(_pill_qss(current_palette(), kind))
        if on_click is not None:
            c.setCursor(Qt.PointingHandCursor)
            c.mousePressEvent = lambda _e, f=on_click: f()
        return c

    def _make_outline_chip(self, text: str, color: str, on_click=None, border_color=None):
        """배경 없는(테두리만) 요약 칩. color=글자색, border_color=테두리색(없으면 color)."""
        c = self._fill_chip(label(text))
        c.setStyleSheet(_outline_pill_qss(color, border_color))
        if on_click is not None:
            c.setCursor(Qt.PointingHandCursor)
            c.mousePressEvent = lambda _e, f=on_click: f()
        return c

    def _make_ghost_chip(self, text: str, fg: str, on_click=None):
        """배경 고스트(surface_alt) + 글자색만 지정하는 칩(적용/거절/직접수정)."""
        c = self._fill_chip(label(text))
        c.setStyleSheet(_ghost_pill_qss(current_palette(), fg))
        if on_click is not None:
            c.setCursor(Qt.PointingHandCursor)
            c.mousePressEvent = lambda _e, f=on_click: f()
        return c

    @staticmethod
    def _clear_layout(lay):
        while lay.count():
            it = lay.takeAt(0)
            w = it.widget()
            if w:
                w.hide()            # 유령 창 방지 — _rebuild_cards 주석 참조
                w.setParent(None)
                w.deleteLater()

    def _update_cat_summary(self):
        """집계 칩 갱신 — 2행 배치.

        1행: 전체 · 미적용 · 검수 필요(필터 선택). 전체↔미적용은 선택된 쪽이
             primary(채움), 나머지는 테두리로 모양을 맞바꾼다(기본 선택=전체).
             검수 필요는 선택 시 진한 경고색+흰글씨, 평소엔 연한 경고 칩.
        2행: 적용(녹)·거절(적)·직접수정(청) — 배경 고스트, 글자만 색.
        모든 칩은 라벨 레귤러·숫자만 볼드.

        ⚠ **숫자만 달라졌으면 칩을 다시 만들지 않는다**(2026-07-27). 예전엔 호출 때마다
        세 레이아웃을 비우고 칩 6개를 새로 만들었는데, 카드를 하나 처리할 때마다 집계
        영역이 **사라졌다 나타나는 깜빡임**으로 보였다(사용자 보고). 칩의 구성(활성 필터·
        '검수 필요' 칩 유무)이 그대로면 라벨 텍스트만 갈아 끼운다 — 위젯이 파괴되지
        않으니 깜빡임도, 재생성 비용도 없다.
        """
        if not hasattr(self, "_cat_flow"):
            return
        pal = current_palette()

        from collections import Counter
        cnt, total, accepted, rejected, edited = Counter(), 0, 0, 0, 0
        for o in self._occ:
            if o.get("shadowed"):
                continue
            total += 1
            st = o["status"]
            accepted += st == "accepted"
            rejected += st == "rejected"
            edited += bool(o["c"].get("_edited"))
            cnt[_display_category(o["c"])] += 1
        pending = total - accepted - rejected
        review_n = cnt.get(REVIEW_CAT, 0)

        # 칩 텍스트(순서 고정) — 구성이 같으면 이 값만 갈아 끼운다.
        texts = [_count_html("전체 ", total), _count_html("미적용 ", pending)]
        if review_n:
            texts.append(_count_html("검수 필요 ", review_n))
        texts += [_count_html("적용 ", accepted), _count_html("거절 ", rejected),
                  _count_html("직접수정 ", edited)]
        # 구성 서명: 활성 필터(칩 모양이 바뀐다) + '검수 필요' 칩 유무(개수가 바뀐다)
        #   + 팔레트(테마 토글 시 색을 다시 입혀야 하므로 반드시 재생성시킨다).
        sig = (self._active_filter, bool(review_n), pal["surface"])
        chips = getattr(self, "_count_chips", None)
        if chips is not None and getattr(self, "_chip_sig", None) == sig and len(chips) == len(texts):
            for chip, t in zip(chips, texts):
                if chip.text() != t:        # 바뀐 것만 — setText는 레이아웃을 무효화한다
                    chip.setText(t)
            self._cat_row_w.setVisible(self._cat_flow.count() > 0)
            return

        # 구성이 달라졌을 때만 전체 재생성(필터 전환·검수 필요 칩 등장/소멸·테마 변경).
        self._clear_layout(self._title_chips_lay)
        self._clear_layout(self._status_row_lay)
        self._clear_layout(self._cat_flow)
        self._count_chips = []
        self._chip_sig = sig

        # ── 1행: 전체 · 미적용 · 검수 필요 (필터 선택) ──
        #   선택된 쪽이 primary(채움), 나머지는 테두리 — 클릭하면 두 칩의 모양이 맞바뀐다.
        def _filter_chip(text, active, target):
            if active:
                return self._make_count_chip(
                    text, "primary", on_click=lambda: self._set_filter(target))
            # 미선택 칩: 글자는 기본색 유지, 테두리만 primary(accent)로.
            return self._make_outline_chip(
                text, pal["text"], on_click=lambda: self._set_filter(target),
                border_color=pal["accent"])

        def _add(lay, chip):
            lay.addWidget(chip, 1)
            self._count_chips.append(chip)   # texts와 같은 순서로 쌓는다

        _add(self._title_chips_lay, _filter_chip(
            texts[0], self._active_filter is None, None))
        _add(self._title_chips_lay, _filter_chip(
            texts[1], self._active_filter == PENDING_FILTER, PENDING_FILTER))
        # 검수 필요 — 선택 시 진한 경고색+흰글씨, 평소엔 연한 경고 칩.
        if review_n:
            kind = "review_active" if self._active_filter == REVIEW_CAT else "review"
            _add(self._title_chips_lay, self._make_count_chip(
                texts[2], kind, on_click=lambda: self._set_filter(REVIEW_CAT)))

        # ── 2행: 적용(녹)·거절(적)·직접수정(청) — 배경 고스트, 글자만 색 ──
        _add(self._status_row_lay, self._make_ghost_chip(texts[-3], pal["success"]))
        _add(self._status_row_lay, self._make_ghost_chip(texts[-2], pal["error"]))
        _add(self._status_row_lay, self._make_ghost_chip(
            texts[-1], pal.get("info", pal["accent"])))

        # 카테고리행은 이제 비어 있음(검수 필요는 1행으로 이동) — 빈 줄 여백 제거.
        self._cat_row_w.setVisible(self._cat_flow.count() > 0)

    def _set_filter(self, cat):
        """필터 토글 — 같은 칩 재클릭 시 해제. 카드만 필터(미리보기는 전체).
        cat: None(전체) · PENDING_FILTER(미선택만) · 카테고리명."""
        self._active_filter = None if self._active_filter == cat else cat
        self._rebuild_cards()
        self._emit_counts()

    def _occ_matches_filter(self, occ) -> bool:
        """현재 활성 필터에 이 등장이 보여야 하는지."""
        flt = getattr(self, "_active_filter", None)
        if flt is None:
            return True
        if flt == PENDING_FILTER:
            return occ["status"] == "pending"
        return _display_category(occ["c"]) == flt

    def _rebuild_cards(self):
        # 프리페치는 재구성 중 옛 목록을 건드리지 않게 먼저 세운다(끝에서 재시작).
        if hasattr(self, "_prefetch_timer"):
            self._prefetch_timer.stop()
        # 카드별 hide+setParent(None)+deleteLater 대신 콘텐츠 위젯 통째 교체(_new_scroll_content).
        #   장당 1.5ms의 분리 비용이 사라지고(200장 309ms→64ms), 위젯이 최상위 창이 되는
        #   구간 자체가 없어 유령 창(빈 'python' 창) 위험도 원천 제거된다.
        self._cards.clear()
        self._new_scroll_content()
        self._loaded_card_count = 0
        # 첫 배치는 화면을 채울 만큼만 — 나머지는 유휴 프리페치가 이어 만든다.
        #   (50장 일괄은 재구성 때마다 ~433ms 프리즈였다.)
        self._load_more_cards(self._INITIAL_CARDS)

    def _load_more_cards(self, batch_size=50):
        if not hasattr(self, '_occ'): return
        n = len(self._occ)
        idx = self._loaded_card_count
        if idx >= n:
            return
        # 필터가 켜지면 매칭 카드가 띄엄띄엄 있어, '등장 인덱스'로만 batch를 끊으면
        #   첫 50개 중 매칭이 1~2개뿐이라 카드가 거의 안 뜨고, 스크롤도 안 생겨 추가
        #   로드 트리거가 안 걸린다(검수 47건인데 1건만 보이던 버그). 그래서 '실제로
        #   생성한 카드 수'를 기준으로 batch를 채운다 — 매칭을 찾을 때까지 등장을 훑는다.
        added = 0
        while idx < n and added < batch_size:
            occ = self._occ[idx]
            idx += 1
            if occ.get("shadowed"):
                continue   # 더 긴 교정에 가려진 중복 등장 — 카드 없음
            if not self._occ_matches_filter(occ):
                continue   # 활성 필터(카테고리/미선택)에 맞는 카드만 노출
            card = self._create_card(occ, occ["uid"])
            self._scroll_layout.insertWidget(self._scroll_layout.count() - 1, card)
            self._cards.append(card)
            added += 1
        self._loaded_card_count = idx
        # ⚠ 여기서 _emit_counts를 부르지 않는다 — 집계는 self._occ에서 나오므로 카드를
        #   더 만든다고 달라지지 않는데(호출부가 이미 각자 emit한다), 칩 위젯을 매번
        #   파괴·재생성해 배치마다 헛비용이 붙었다.
        self._schedule_prefetch()

    def refresh_theme(self):
        self._apply_search_theme()   # 형광펜 색은 _refresh_preview 안의 재검색이 갱신
        if self._fam_mode:
            # 가족 카드는 점진 로딩 대상이 아니라 _rebuild_cards가 못 다룬다 — 통째로 다시 만든다.
            self._build_family_cards()
            self._refresh_preview()
            self._apply_card_theme()
            return
        self._rebuild_cards()
        self._refresh_preview()
        self._apply_card_theme()
        self._update_cat_summary()   # 집계/요약 칩 색을 새 테마로 재적용

    def _apply_card_theme(self):
        pal = current_palette()
        # ⚠ `local_qss` — 이 선언은 하위 트리 전체(`*`)에 걸리고 **툴팁까지** 덮는다.
        #   그대로 두면 라이트 모드 검수 카드 툴팁이 흰 바탕 + 흰 글씨가 된다(실측).
        self._inner_card.setStyleSheet(local_qss(
            f"background: {pal['surface']}; border: none; border-radius: 12px;"))
        if hasattr(self, "_sec_divider"):
            self._sec_divider.setStyleSheet(f"background: {pal['border']}; border: none;")
