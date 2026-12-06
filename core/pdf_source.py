"""
core/pdf_source.py — PDF 원고를 **교정 원본**으로 읽는다
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
한/글 원고는 브리지가 문단 단위 텍스트를 내준다. PDF에는 문단이 없다 — 있는 것은
**쪽 위에 놓인 글자와 그 좌표**뿐이다. 이 모듈은 그것을 교정 파이프라인이 읽을 수
있는 문단 텍스트로 다시 짜고, 텍스트의 **글자 하나하나가 PDF의 어느 글자였는지**를
함께 기억한다(`PdfText`). 그래서 PDF 원본의 주석은 검색이 아니라 **검수 패널이 본
바로 그 자리**(추출 텍스트 구간 → PDF 글자 번호)에 붙는다
(`output.pdf_annotator.annotate_spots`).

★왜 검색이 아니라 자리인가 — 한/글→PDF 경로(`annotate`)는 원문을 PDF에서 다시 찾아
  개수로 짝짓는다. 그 길의 함정(공백 무시 검색·줄바꿈 낀 반대 표기·머리말 반복 —
  docs/output-and-apply.md '세 산출물은 같은 자리를 표시한다')이 전부 "찾은 것이 그
  자리인가"를 모르는 데서 나왔다. PDF 원본은 추출 텍스트 자체가 PDF에서 나왔으므로
  자리를 **알고 있다** — 다시 찾을 이유가 없다.

★줄 이어 붙이기(실측 2026-12-06 · 조판 책 실파일 111쪽 InDesign · 한/글 PDF 2종)
  pdfium은 화면의 줄마다 `\\r\\n`을 넣는다. 한국어 조판은 낱말 중간에서도 줄을 바꾸므로
  ('있으\\r\\n며'), 줄을 어떻게 잇느냐가 곧 띄어쓰기 판정의 입력이다 — 잘못 이으면
  없는 띄어쓰기 오류를 만든다.
  · 증거 ① **줄 끝 공백**: 공백 자리에서 줄이 바뀌면 pdfium이 공백을 남긴다
    ('외교, \\r\\n안보와'). 낱말 중간이면 남기지 않는다. InDesign·한/글 PDF 모두 같았다
    (줄 끝 공백 1,522/3,707 · 184/555 — 나머지는 낱말 중간 또는 문단·칸 끝).
  · 증거 ② **줄이 칸 오른쪽 끝까지 찼는가**: 공백 없는 줄 끝은 '낱말 중간에서 바뀜'과
    '문단·제목이 거기서 끝남'('불가능하다.|필요한', '것인가|한국의')을 글자만으로는 못
    가른다. 양쪽 정렬 본문은 줄이 칸 끝에 닿을 때만 넘어가므로, 같은 오른쪽 끝을 가진
    줄이 여럿인 **칸 끝**에 닿은 줄만 '이어지는 줄'로 본다.
  · 증거 ③ **주 글꼴**: 칸을 채운 줄이라도 다음 줄과 주 글꼴(한글 글자의 다수)이 다르면
    문단이 바뀐 것이다 — 장 제목 줄이 우연히 칸 끝에 닿은 경우('… 배출 등)|일반적으로'
    돋움→바탕, 한글 원고 대조에서 발견 2026-12-06).
  ★한글 원고 대조(2026-12-06 — 한/글 원고를 한/글로 PDF 변환해 두 경로의 글을 비교)로 정한 것:
  · 줄 끝 공백 증거는 원고의 공백 글자만이다 — pdfium이 **만들어 넣은** 공백(generated)은
    줄바꿈을 메운 것이다('"|왜'가 '" 왜'로).
  · 칸 끝은 그 칸 글이 닿는 **가장 먼** 자리다 — 같은(1.5pt 안) 자리에서 시작한 줄이 그보다
    더 많이 멀리 나가면 칸 끝이 아니다(한자 이름이 같은 폭으로 끝나 표 칸이 붙었다, `_overrun`).
    문서 여러 쪽에 되풀이되는 칸 끝에는 적용하지 않는다.
  · 작은 문장부호 상자(따옴표·쉼표·마침표·글머리 점)는 줄을 가르는 기준이 아니다 — '활용형’,'의
    '’'(위)와 ','(아래) 상자 차로 쉼표가 다른 줄로 떨어져 엉뚱한 자리에 붙었다. 작은 글자가 어느
    줄 것인지는 왼쪽으로 되돌아갔는가·세로 범위로 가른다(`_visual_rows`).
  · 낱말에 붙은 위첨자 각주 번호('따랐다²⁾')는 본문 글에서 뺀다 — 한글 원고 경로도 번호를
    본문에 넣지 않는다(`_footnote_marks`).
  · 줄 안에 글자 두 개보다 넓은 빈칸이 있으면 표 행·탭 차례 줄이다 — 그 줄 끝에서는
    잇지 않는다(`_wide_gap`). '❍ 꼬리표:' 뒤 탭 너머 같은 줄 본문은 한 줄로 합친다(`_label_row`).
  · 영문 낱말 사이(영문자|영문자·숫자)는 띄운다 — 한/글 PDF는 거기 줄 끝 공백이 없었다.
  · 첨자('kg/m³'·'CO₂')는 같은 줄이다 — 작은 글자에서 줄을 자르지 않고, pdfium이 첨자 뒤에서
    끊은 같은 화면 줄 조각은 다시 붙인다(`_same_row`). 첨자로 끝난 줄 뒤는 증거가 없다.
  ⚠ 이어 붙일 근거가 없으면 **줄바꿈(\\n)으로 남긴다**. 붙여야 할 것을 못 붙이면 조각
    낱말 하나가 남지만, 떼야 할 것을 붙이면 없는 낱말('끝났다저자')이 생겨 교정
    카드가 된다.

★읽는 순서 — pdfium의 글자 순서는 내용 스트림 순서라 **읽는 순서가 아니다**. 실측:
  펼침면(2쪽을 한 장에 담은 PDF 쪽)에서 오른쪽 면 본문이 왼쪽 면보다 먼저 나와, 쪽을
  넘어가는 문장('사전학습을 마|친 기반 모델에')이 서로 멀리 떨어졌다. 그래서
  · 면(panel)을 가른다 — 면 경계를 넘는 pdfium 줄(양쪽 꼬리말이 한 줄로 나옴)도 자른다.
  · 면 안이 다단이면(세 줄 이상인 비슷한 폭의 글상자가 칸을 이룸) 칸을 가로지르는 넓은
    글상자(제목·초록·그림 캡션)를 **구획 경계**로 삼아 구획마다 칸 순서로 읽는다.
  · 칸 끝에서 끊긴 문단은 **같은 칸 바로 아래**, **다음 칸·면·쪽의 같은 폭 글상자**,
    **다음 면의 첫 글상자**(같은 틀 · 또는 글머리 문단의 내어쓰기 자리) 가운데 처음
    만나는 것으로 잇는다. 같은 칸 아래쪽에 같은 틀의 다른 글상자가 먼저 나오면 문단은
    거기서 끝난 것이다(더 뒤지면 엉뚱한 글상자를 끌어 온다). 잇는 자리는 같은 면이나
    **바로 다음 면**까지다 — 면 하나를 통째로 건너뛰지 않는다. 다음 면 첫 글상자는 원래
    틀보다 넓으면 받지 않는다(쪽 폭 표 캡션이 낱말 가운데 끼었다 — '혼|Table 2.|합치는').
  · 표 칸은 잇지 않는다 — 옆 칸 글상자와 행으로 맞물린(위 끝·세로 가운데가 같은) 글상자가
    한 구획에 셋 이상이면 표다(`_mark_grid`). 2칸 표는 2단 본문과 모양이 같아, 오른쪽 칸
    마지막 칸이 다음 쪽 왼쪽 칸 첫 칸을 끌어 왔다('…)과제명', 한글 원고 대조).
  ⚠ 표는 칸 단위로만 읽는다 — 행이 고르지 않은 표(칸 안 줄이 서로 다른 높이에 흩어짐)는
    칸 글이 조각으로 갈려, 칸 안에서 닫힌 괄호도 PDF 글에서는 안 닫힌 괄호로 보인다
    (실측 한/글 PDF 2단 논문 표 '[ex. …|… ℃]' → 괄호 카드). 표 구조 복원은 범위 밖이다.

★머리말·꼬리말 — 같은 자리(왼쪽 끝 또는 오른쪽 끝)·같은 글(숫자 무시)이 3쪽 이상
  반복되는 줄은 **첫 등장만** 남긴다. 한/글 원고에서 머리말이 스토리에 한 번 있는 것과
  같은 취급이다(오타가 있으면 한 번은 잡히고, 쪽마다 같은 카드가 쌓이지 않는다). 남긴
  첫 등장은 본문과 잇지 않는다(`head`).

⚠ core는 GUI 비의존이다 — PySide6를 들여오지 말 것. pypdfium2는 **호출 시점에** 들여온다
  (pdf_annotator와 같은 관용구 — 없으면 PDF 원본만 쓸 수 없게 된다).
⚠ PyMuPDF(fitz) 금지 — AGPL(pdf_annotator 머리말 참조).
"""

import os
import re
import threading
import unicodedata
from array import array


PDF_EXT = ".pdf"


def is_pdf(path: str) -> bool:
    """교정 원본이 PDF인가 — 확장자 판정 한 곳(설정 화면·워커·결과 화면이 함께 쓴다)."""
    return bool(path) and os.path.splitext(path)[1].lower() == PDF_EXT


class PdfSourceError(RuntimeError):
    """PDF를 원본으로 읽지 못함 — 메시지는 사용자에게 그대로 보인다."""


# ── 튜닝 상수 ─────────────────────────────────────────────────────────────
#   단위: 줄 높이(h, 글자 상자 높이 ≈ 글자 크기)의 배수. pt 고정값을 쓰지 않는 이유는
#   본문 9pt와 표지 30pt가 한 파일에 섞이기 때문이다.
_SIZE_TOL      = 0.20   # 같은 글상자로 볼 줄 높이 차
_GAP_MIN       = -0.35  # 줄 간 세로 간격 하한(겹침 허용)
_GAP_MAX       = 1.6    # 줄 간 세로 간격 상한 — 넘으면 다른 글상자(줄 간격 200%까지)
_FULL_MIN_W    = 10.0   # '칸을 채운 줄'의 최소 폭(글자 ~10자) — 짧은 제목 줄 배제
_EDGE_TOL      = 0.35   # 칸 오른쪽 끝 판정 오차(최소 1.5pt)
_EDGE_MIN_HITS = 3      # 같은 오른쪽 끝을 가진 줄이 이만큼 있어야 '칸 끝'
_DOC_EDGE_PAGES = 3     # 문서 전체 칸 끝: 이 수 이상의 쪽에서 같은 자리에 칸 끝이 나와야 한다
_DOC_EDGE_SHARE = 0.05  # …그리고 그 면 자리의 넓은 줄 가운데 이 비율 이상이 거기서 끝나야 한다
_INDENT        = 0.6    # 이만큼 들어가 시작하면 새 문단(첫 줄 들여쓰기)
_PULL_WINDOW   = 60     # 끊긴 문단의 이어질 글상자를 찾아볼 범위(글상자 수 · 다음 쪽까지만)
_PULL_WIDTH    = 0.10   # 이어질 글상자의 폭 허용 차(비율)
_REPEAT_PAGES  = 3      # 머리말·꼬리말 판정 — 같은 자리 반복 쪽 수
_ROW_TOL       = 0.3    # 표 행 맞물림 — 옆 칸 글상자와 위 끝 또는 세로 가운데가 이만큼(× 글자 높이) 안
_GRID_MIN      = 3      # 한 구획에서 옆 칸과 맞물린 글상자가 이 수 이상이면 표로 본다(`_mark_grid`)

# 문장이 끝난 줄 — 칸을 채웠어도 다음 줄과 붙이지 않는다('…한다.' + '다음 문단').
#   각주 번호('…했다.[2]')·닫는 따옴표·괄호 뒤도 끝으로 본다.
_TERMINAL_RE = re.compile(r"[.?!。…][\"'”’)\]」』〕>]*(\[\d+(?:[,\-–]\d+)*\])?$")
# 차례의 점선 끝 쪽 번호('제1절 … ········ 2') — 칸을 채웠어도 항목이 끝난 줄이다.
_LEADER_RE = re.compile(r"[·.…‥⋯・]{3,}\s*\d+\s*$")
# 글머리 — 이 글자로 시작하는 줄은 새 항목이다.
#   '(3) …'(번호 항목)·'[15] …'(참고문헌 번호)도 새 항목이다. 가운뎃점 꼴(・·ㆍ∙)도 글머리다 —
#   줄 머리 금칙이라 문단 중간 줄이 이 글자로 시작하지 않는다(실측 조판 책 실파일 크레디트 쪽
#   '・진행 및 총괄 …|・저자(안) …': 글머리로 못 읽어 다음 쪽 항목을 끌어다 붙였다).
_BULLET_RE = re.compile(
    r"^(?:[•◦▪▫■□●○◯◆◇▶▷►※☞✓✔❍❏◎➢➤▸\-‐‑–—・·ㆍ∙]|\d{1,2}[.)]\s|\(\d{1,2}\)|\[\d{1,3}\]|[①-⑳])")


class _Line:
    # parts: 이 줄을 이루는 pdfium 글자 구간들 — 보통 하나. pdfium이 첨자 뒤에서 끊은 같은
    #   화면 줄의 조각을 다시 붙이면 둘 이상이 된다(`_same_row`). font: 줄의 주 글꼴(`_line_font`).
    __slots__ = ("page", "panel", "s", "e", "text", "trail", "trail_idx", "parts", "font", "tail_small", "gapped",
                 "left", "right", "bottom", "top", "h", "full", "key", "head")

    @property
    def width(self):
        return self.right - self.left


class _Block:
    # grid: 표 칸으로 읽힌 글상자(`_mark_grid`) — 다른 글상자와 문단을 잇지 않는다.
    __slots__ = ("lines", "left", "right", "top", "bottom", "panel", "page", "col", "grid")

    def __init__(self, first):
        self.lines = [first]
        self.page = first.page
        self.panel = first.panel
        self.col = 0
        self.grid = False

    def finish(self):
        ls = self.lines
        self.left = min(l.left for l in ls)
        self.right = max(l.right for l in ls)
        self.top = max(l.top for l in ls)
        self.bottom = min(l.bottom for l in ls)

    @property
    def width(self):
        return self.right - self.left


class PdfText:
    """추출 텍스트 + **글자별 출처**(PDF 쪽·pdfium 글자 번호).

    `text[i]`는 PDF `pg[i]`쪽(0-based)의 pdfium 글자 `[cs[i], ce[i])`에서 왔다.
    pg가 -1인 글자는 줄·글상자 사이에 끼운 **구분자**(줄바꿈 등)로 PDF에 대응하는
    글자가 없다.
    """

    def __init__(self, text, page_count, pg, cs, ce, stats=None):
        self.text = text
        self.page_count = page_count
        self._pg, self._cs, self._ce = pg, cs, ce
        self.stats = stats or {}

    # ── 조회 ────────────────────────────────────────────────────────────
    def page_of(self, pos: int):
        """텍스트 위치 → PDF 쪽 번호(1-based). 구분자면 가까운 글자의 쪽."""
        n = len(self.text)
        if not 0 <= pos < n:
            return None
        for i in range(pos, min(n, pos + 64)):
            if self._pg[i] >= 0:
                return self._pg[i] + 1
        for i in range(pos - 1, max(-1, pos - 64), -1):
            if self._pg[i] >= 0:
                return self._pg[i] + 1
        return None

    def char_ranges(self, pos: int, end: int) -> list:
        """텍스트 구간 → [(쪽 0-based, pdfium 시작, pdfium 끝)…] — 이어진 글자끼리 묶는다.

        ⚠ 쪽을 넘는 구간('사전학습을 마|친')은 쪽마다 한 조각씩 나온다. 같은 쪽 안이라도
          글상자를 건너 이은 자리는 pdfium 번호가 끊기므로 조각이 나뉜다.
        """
        runs = []
        for i in range(max(0, pos), min(end, len(self.text))):
            p = self._pg[i]
            if p < 0:
                continue
            s, e = self._cs[i], self._ce[i]
            if runs and runs[-1][0] == p and runs[-1][2] == s:
                runs[-1][2] = e
            else:
                runs.append([p, s, e])
        return [tuple(r) for r in runs]

    def find_all(self, needle: str) -> list:
        """겹치지 않는 등장 위치 — 검수 패널 `_build_occurrences`와 **같은 규칙**이다
        (그래야 등장 번호 k가 두 쪽에서 같은 자리를 가리킨다)."""
        out = []
        if not needle:
            return out
        start = 0
        t = self.text
        while True:
            i = t.find(needle, start)
            if i < 0:
                return out
            out.append(i)
            start = i + len(needle)

    def pages_by_original(self, originals) -> dict:
        """{원문: [등장별 PDF 쪽…]} — 한/글 `locate_originals`와 같은 모양.
        못 찾은 원문은 키가 없다(브리지와 같은 약속)."""
        res = {}
        for o in originals:
            pos = self.find_all(o)
            if pos:
                res[o] = [self.page_of(p) for p in pos]
        return res


# ══════════════════════════════════════════════════════════════════════════
# 추출
# ══════════════════════════════════════════════════════════════════════════
_CACHE_LOCK = threading.Lock()
_CACHE = {}      # {(경로, 크기, 수정시각): PdfText} — 한 파일만 들고 있는다


def extract_cached(path: str) -> PdfText:
    """같은 파일(경로·크기·수정 시각)이면 다시 판독하지 않는다.

    분석(추출 + [9.5] 문서 대조)과 적용(쪽 번호 + 주석 자리)이 같은 파일을 네 번 연다 —
    111쪽에 1~2초라 매번 읽어도 되지만, 네 번 모두 **같은 결과**여야 한다는 점이 더
    중요하다(자리 번호가 텍스트 위치에 묶여 있다).
    """
    try:
        st = os.stat(path)
        key = (os.path.abspath(path), st.st_size, int(st.st_mtime))
    except OSError as exc:
        raise PdfSourceError(f"PDF 파일을 열 수 없습니다: {exc}")
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
    if hit is not None:
        return hit
    doc = extract(path)
    with _CACHE_LOCK:
        _CACHE.clear()
        _CACHE[key] = doc
    return doc


def extract(path: str) -> PdfText:
    try:
        import pypdfium2 as pdfium
    except Exception as exc:     # ImportError + DLL 로드 실패
        raise PdfSourceError(f"PDF 판독 라이브러리를 불러오지 못했습니다 (pypdfium2): {exc}")

    try:
        pdf = pdfium.PdfDocument(path)
    except Exception as exc:
        msg = str(exc)
        if "password" in msg.lower():
            raise PdfSourceError("암호가 걸린 PDF는 열 수 없습니다. 암호를 해제한 뒤 다시 시도하세요.")
        raise PdfSourceError(f"PDF 파일을 열 수 없습니다: {msg}")

    try:
        n_pages = len(pdf)
        geoms = []
        for pi in range(n_pages):
            page = pdf[pi]
            try:
                l, b, r, t = page.get_cropbox()
            except Exception:
                w, h = page.get_size()
                l, b, r, t = 0.0, 0.0, w, h
            geoms.append((l, b, r, t))
            try:
                page.close()
            except Exception:
                pass
        panel_w = _panel_width(geoms)

        chars_by_page = []      # [str — 글자 번호 = 문자열 위치]
        lines = []
        for pi in range(n_pages):
            page = pdf[pi]
            tp = page.get_textpage()
            try:
                raw = _page_chars(pdfium, tp)
                chars_by_page.append(raw)
                lines.extend(_split_lines(tp, raw, pi, geoms[pi], panel_w))
            finally:
                for o in (tp, page):
                    try:
                        o.close()
                    except Exception:
                        pass
    finally:
        try:
            pdf.close()
        except Exception:
            pass

    stats = {"pages": n_pages}
    lines = _drop_running_heads(lines, stats)
    _mark_full(lines)
    blocks = _build_blocks(lines)
    blocks = _order_blocks(blocks)
    return _assemble(blocks, chars_by_page, n_pages, stats)


def _panel_width(geoms) -> float:
    """한 면(낱쪽)의 폭 — 펼침면을 가를 기준.

    세로로 긴 쪽이 하나라도 있으면 그중 가장 좁은 폭(실측 조판 책 실파일: 낱쪽 430.9pt
    · 펼침면 861.7 · 표지 1448.5). 전부 가로로 길면(가로 문서) 쪽 폭 그대로 — 가르지 않는다.
    """
    portrait = [r - l for (l, b, r, t) in geoms if (r - l) < (t - b)]
    if portrait:
        return min(portrait)
    return max((r - l) for (l, b, r, t) in geoms) if geoms else 1.0


def _page_chars(pdfium, tp) -> str:
    """pdfium 글자 번호 = 문자열 위치인 텍스트.

    ⚠ `get_text_range()`는 UTF-16을 풀어 주므로 BMP 밖 글자(이모지 등)가 있으면 길이가
      글자 수와 어긋난다 — 그때만 글자별로 다시 읽는다.
    """
    n = tp.count_chars()
    if n <= 0:
        return ""
    raw = tp.get_text_range(0, n)
    if len(raw) == n:
        return raw
    out = []
    for i in range(n):
        try:
            out.append(chr(pdfium.raw.FPDFText_GetUnicode(tp, i)) or " ")
        except Exception:
            out.append(" ")
    return "".join(out)


_WS = " \t 　﻿"


def _split_lines(tp, raw: str, pi: int, geom, panel_w: float) -> list:
    """pdfium 텍스트를 화면 줄로 자르고 줄마다 상자를 잰다."""
    pl, _pb, pr, _pt = geom
    page_w = max(1.0, pr - pl)
    n_panels = max(1, int(round(page_w / panel_w))) if panel_w > 0 else 1
    pw = page_w / n_panels
    out = []
    n = len(raw)
    a = 0
    while a < n:
        # 줄 끝 찾기 — pdfium은 `\r\n`, 드물게 홑 `\n`·`\r`.
        b = a
        while b < n and raw[b] not in "\r\n":
            b += 1
        nxt = b
        while nxt < n and raw[nxt] in "\r\n" and nxt - b < 2:
            nxt += 1
        rows = _visual_rows(tp, raw, a, b)
        if n_panels > 1:
            rows = [r for s, e in rows for r in _panel_rows(tp, raw, s, e, pl, pw, n_panels)]
        for s, e in rows:
            ln = _make_line(tp, raw, pi, s, e)
            if ln is None:
                continue
            ln.panel = (min(n_panels - 1, max(0, int((ln.left - pl) // pw)))
                        if ln.h > 0 else 0)
            if out and _same_row(tp, raw, out[-1], ln):
                _merge_row(out[-1], ln)
                continue
            if out and _label_row(out[-1], ln, pw):
                out[-1].parts.append(_SEP_SPACE)
                out[-1].text += " "
                _merge_row(out[-1], ln)
                continue
            out.append(ln)
        a = nxt if nxt > b else b + 1
    return out


def _font_size(h, idx: int) -> float:
    try:
        from pypdfium2 import raw as pr
        return float(pr.FPDFText_GetFontSize(h, idx))
    except Exception:
        return 0.0


def _small_at(tp, raw: str, idx: int, ref_from: int, ref_to: int) -> bool:
    """idx 글자가 같은 줄 글자보다 확연히 작은가(위·아래 첨자) — ref 구간의 가장 큰 글자와 잰다."""
    h = getattr(tp, "raw", tp)
    fs = _font_size(h, idx)
    if fs <= 0:
        return False
    ref = 0.0
    for k in range(max(ref_from, idx - 12), min(ref_to, idx + 12)):
        if k != idx and raw[k] not in _WS and raw[k] not in "\r\n":
            ref = max(ref, _font_size(h, k))
    return ref > 0 and fs < 0.8 * ref


def _same_row(tp, raw: str, a, b) -> bool:
    """b가 a와 **같은 화면 줄의 바로 뒤 조각**인가 — pdfium이 첨자 뒤에서 줄을 끊은 경우.

    실측(한/글 PDF 2단 논문): '이산화탄소(CO₂' 뒤에서 pdfium이 `\\r\\n`을 넣고 ') 배출량은'을
    다음 줄로 냈다. 그대로 두면 '(CO2\\n)'이 되어 한글 원고와 글이 달라진다. 줄 사이가 거의
    붙어 있고(글자 0.35개 이하) 세로로 겹치며, **이음매 한쪽 글자가 첨자**일 때만 붙인다 —
    붙어 있는 표 칸을 잇지 않기 위한 조건이다.
    """
    if (a.page != b.page or a.panel != b.panel or a.h <= 0 or b.h <= 0 or a.trail
            or b.s <= a.e):
        return False
    hm = min(a.h, b.h)
    ov = min(a.top, b.top) - max(a.bottom, b.bottom)
    gap = b.left - a.right
    if ov < 0.6 * hm or not (-0.5 <= gap <= 0.35 * hm):
        return False
    return (_small_at(tp, raw, a.e - 1, a.parts[-1][0], a.e)
            or _small_at(tp, raw, b.s, b.s, b.e))


_SEP_SPACE = (-1, -1)    # parts 안의 만든 공백 — PDF 글자에 대응하지 않는다


def _label_row(a, b, panel_w: float) -> bool:
    """a가 **꼬리표**('❍ 당위원회(党委):')이고 b가 탭 뒤 같은 줄에 이어지는 본문인가.

    pdfium은 탭으로 벌어진 같은 줄을 두 줄로 낸다. 그러면 본문 조각(오른쪽)과 그 아래
    내어쓴 다음 줄이 가로로 겹치지 않아 한 글상자로 묶이지 못하고, 칸 끝에서 끊긴 낱말이
    갈라진다(실측 한/글 PDF '… 보장하고 소|장을 감독함.'). 콜론으로 끝나는 짧은 꼬리표만
    붙인다 — 2단 조판에서 같은 높이의 왼쪽 칸 줄과 오른쪽 칸 줄을 붙이지 않기 위해서다.
    """
    if a.page != b.page or a.panel != b.panel or a.h <= 0 or b.h <= 0:
        return False
    if not a.text.rstrip().endswith((":", "：")) or a.width > 0.6 * panel_w:
        return False
    hm = max(a.h, b.h)
    if abs(a.h - b.h) > _SIZE_TOL * hm:
        return False
    ov = min(a.top, b.top) - max(a.bottom, b.bottom)
    gap = b.left - a.right
    return ov >= 0.6 * min(a.h, b.h) and 0.35 * hm < gap <= 4.0 * hm


def _merge_row(a, b):
    """b를 a 뒤에 붙인다(`_same_row`가 참일 때) — 글자 구간은 따로 기억한다."""
    a.parts.extend(b.parts)
    a.text += b.text
    a.e = b.e
    a.trail, a.trail_idx = b.trail, b.trail_idx
    a.left, a.right = min(a.left, b.left), max(a.right, b.right)
    a.bottom, a.top = min(a.bottom, b.bottom), max(a.top, b.top)
    a.h = max(0.5, a.top - a.bottom)
    a.font = a.font or b.font
    a.tail_small = b.tail_small
    a.gapped = b.gapped


def _make_line(tp, raw: str, pi: int, a: int, b: int):
    """[a, b) 글자로 줄 하나 — 앞뒤 공백을 걷고, 끝 공백이 있었는지(줄 끝 공백 증거)를 기억한다."""
    s0 = a
    while s0 < b and raw[s0] in _WS:
        s0 += 1
    e0 = b
    while e0 > s0 and raw[e0 - 1] in _WS:
        e0 -= 1
    if e0 <= s0:
        return None
    ln = _Line()
    ln.page, ln.s, ln.e = pi, s0, e0
    ln.text = raw[s0:e0]
    # 줄 끝 공백 증거는 **원고에 있는 공백 글자**만이다. pdfium이 만들어 넣은 공백(generated)은
    #   줄바꿈 자리를 메운 것일 뿐이다 — 실측 한/글 PDF: 여는 따옴표로 끝난 줄 뒤에 만든 공백이
    #   붙어 '" 왜'가 됐다(원고는 '"왜'). 만든 공백은 대개 문단 끝 줄에 붙는다.
    ln.trail_idx = next((k for k in range(e0, b) if raw[k] in _WS and not _generated(tp, k)), -1)
    ln.trail = ln.trail_idx >= 0
    box = _union_rect(tp, s0, e0 - s0)
    if box is None:
        ln.left = ln.right = ln.bottom = ln.top = 0.0
        ln.h = 0.0
    else:
        ln.left, ln.bottom, ln.right, ln.top = box
        ln.h = max(0.5, ln.top - ln.bottom)
    ln.full = False
    ln.head = False
    ln.key = None
    ln.panel = 0
    ln.parts = [(s0, e0)]
    marks = _footnote_marks(tp, raw, s0, e0)
    if marks:
        parts, p = [], s0
        for ms, me in marks:
            if ms > p:
                parts.append((p, ms))
            p = me
        if e0 > p:
            parts.append((p, e0))
        ln.parts = parts or [(s0, e0)]
        ln.text = "".join(raw[s:e] for s, e in ln.parts)
    last = ln.parts[-1][1] - 1
    ln.font = _line_font(tp, raw, s0, e0)
    ln.tail_small = _small_at(tp, raw, last, s0, e0)
    ln.gapped = _wide_gap(tp, raw, s0, e0, ln.h)
    return ln


# 한/글 각주·미주 번호의 기본 모양 '1)' — 낱말에 붙은 위첨자 숫자 + 닫는 괄호.
_FOOTNOTE_RE = re.compile(r"(?<=\S)\d{1,3}\)")


def _footnote_marks(tp, raw: str, s: int, e: int) -> list:
    """[s, e) 안의 위첨자 각주 번호 구간 [(시작, 끝)…] — 본문 글에서 뺀다.

    한/글 원고 경로는 각주 번호를 본문 글에 넣지 않는다. PDF에서는 번호가 낱말에 붙은 글자로
    나와('절차를 따랐다²⁾.') 짝 없는 닫는 괄호 카드('따랐다2)'→'(따랐다2)')가 됐다(한글 원고
    대조 2026-12-06). 숫자와 괄호가 **모두** 앞 글자보다 작을 때만 번호로 본다 — 본문 크기의
    '2018)'·'(140 m²)'는 그대로다.
    """
    h = getattr(tp, "raw", tp)
    out = []
    for m in _FOOTNOTE_RE.finditer(raw, s, e):
        if m.start() <= s:
            continue
        ref = _font_size(h, m.start() - 1)
        if ref > 0 and all(0 < _font_size(h, i) < 0.8 * ref for i in range(m.start(), m.end())):
            out.append((m.start(), m.end()))
    return out


def _generated(tp, idx: int) -> bool:
    """pdfium이 만들어 넣은 글자(공백·줄바꿈)인가 — 원고 내용에는 없는 글자."""
    try:
        from pypdfium2 import raw as pr
        return bool(pr.FPDFText_IsGenerated(getattr(tp, "raw", tp), idx))
    except Exception:
        return False


def _wide_gap(tp, raw: str, s: int, e: int, h: float) -> bool:
    """줄 안에 글자 두 개보다 넓은 빈칸이 있는가 — **표의 행**이나 **탭 차례 줄**이다.

    그런 줄은 칸 끝에 닿아도 낱말이 넘어간 줄이 아니다. 실측 한/글 PDF:
      · 점선 없이 탭만 쓴 차례('접근 방법 ⇥ 11')가 다음 항목과 붙었다('11Ⅱ.' · '43<표').
      · 표의 한 행('Final boiling point … Max 300.0 ⇥ - ⇥ -')이 pdfium에서 한 줄로 나오고,
        마지막 칸이 모두 같은 자리라 칸을 채운 줄로 읽혀 다음 행과 붙었다('-Distillation').
    """
    if h <= 0:
        return False
    lim = 2.0 * h
    prev_r = None
    for k in range(s, e):
        if raw[k] in _WS or raw[k] in "\r\n":
            continue
        try:
            l, _b, r, _t = tp.get_charbox(k)
        except Exception:
            continue
        if prev_r is not None and l - prev_r > lim:
            return True
        prev_r = r
    return False


_FONT_SUBSET = re.compile(r"^[A-Z]{6}\+")


def _line_font(tp, raw: str, a: int, b: int):
    """줄의 **주 글꼴** — 한글 글자의 다수 글꼴 이름(부분 집합 접두 'ABCDEF+' 제거).

    한글이 2자 미만이면 None(증거 없음). 한글만 세는 이유: 한/글은 언어마다 글꼴이 따로라
    같은 문단에서도 영문·숫자는 다른 글꼴이다. 다수를 쓰는 이유: 줄 끝 한 낱말만 굵게 쓴
    강조('… 중요성|을')는 주 글꼴을 바꾸지 않는다 — 줄 전체가 다른 글꼴인 제목 줄만 갈린다.
    """
    try:
        import ctypes
        from pypdfium2 import raw as pr
    except Exception:
        return None
    h = getattr(tp, "raw", tp)
    buf = ctypes.create_string_buffer(128)
    cnt = {}
    n = 0
    for i in range(a, b):
        if not ("가" <= raw[i] <= "힣"):
            continue
        try:
            k = pr.FPDFText_GetFontInfo(h, i, buf, 128, None)
        except Exception:
            return None
        if k <= 0:
            continue
        name = _FONT_SUBSET.sub("", buf.value.decode("utf-8", "replace"))
        cnt[name] = cnt.get(name, 0) + 1
        n += 1
        if n >= 40:          # 줄당 40자면 다수를 정하기에 충분하다
            break
    if n < 2:
        return None
    return max(cnt.items(), key=lambda kv: kv[1])[0]


def _panel_rows(tp, raw: str, a: int, b: int, pl: float, pw: float, n_panels: int) -> list:
    """펼침면 한 줄이 두 면에 걸치면 면 경계에서 자른다.

    pdfium은 같은 높이의 왼쪽 면 꼬리말과 오른쪽 면 꼬리말('184 대전환의 시대 …' +
    'PART 4 … 185')을 한 줄로 낸다. 그대로 두면 꼬리말의 글이 쪽마다 달라져 머리말·꼬리말
    판정을 빠져나가고, 본문에 붙는다(실측 '… 것인가 183세 시나리오는').
    """
    try:
        k = tp.count_rects(a, b - a)
        rects = [tp.get_rect(i) for i in range(k)]
    except Exception:
        return [(a, b)]
    if not rects:
        return [(a, b)]

    def panel_of(x):
        return min(n_panels - 1, max(0, int((x - pl) // pw)))

    if panel_of(min(r[0] for r in rects)) == panel_of(max(r[2] for r in rects) - 0.01):
        return [(a, b)]
    rows = []
    start = a
    prev = None
    for idx in range(a, b):
        if raw[idx] in _WS or raw[idx] in "\r\n":
            continue
        try:
            l, _bt, r, _t = tp.get_charbox(idx)
        except Exception:
            continue
        p = panel_of((l + r) / 2.0)
        if prev is not None and p != prev:
            rows.append((start, idx))
            start = idx
        prev = p
    rows.append((start, b))
    return rows


def _visual_rows(tp, raw: str, a: int, b: int) -> list:
    """pdfium 한 '줄'을 화면의 줄로 다시 자른다 — 보통은 그대로 한 줄이다.

    pdfium이 높이가 다른 글자를 한 줄로 합치는 경우가 둘 있다(실측):
      · 줄 끝 하이픈 — 하이픈을 U+FFFE로 표시하고 `\\r\\n` 없이 다음 줄을 잇는다
        (조판 책 실파일 21쪽 'Quasi\\ufffeDirect': 위아래 두 줄이 29pt 높이의 한 줄로 나옴).
      · 표의 머리 칸 — 두 줄짜리 행에서 세로 가운데 놓인 머리 칸('기대효과')이 오른쪽 칸의
        첫 줄과 한 줄로 나온다(한/글 PDF 실파일 고독사 97쪽: 중심 차 0.87줄).
    그대로 두면 줄 상자가 두 줄 높이가 되어 글상자 묶기·칸 끝 판정이 모두 틀어지고, 표의
    다른 행을 끌어다 잇는다('재인식시키|이미지 예시'). 글자 중심이 **0.7줄 넘게** 움직인
    자리에서 자른다 — 위첨자·아래첨자(각주 번호 등)는 그보다 훨씬 덜 움직인다.
    """
    try:
        k = tp.count_rects(a, b - a)
        rects = [tp.get_rect(i) for i in range(k)]
    except Exception:
        return [(a, b)]
    if len(rects) <= 1:
        return [(a, b)]
    cents = [(r[1] + r[3]) / 2.0 for r in rects]
    hmin = min(max(0.5, r[3] - r[1]) for r in rects)
    if max(cents) - min(cents) <= 0.6 * hmin:
        return [(a, b)]
    h = getattr(tp, "raw", tp)
    boxes = []
    for idx in range(a, b):
        if raw[idx] in _WS or raw[idx] in "\r\n":
            continue
        try:
            l, bt, r, t = tp.get_charbox(idx)
        except Exception:
            continue
        if t - bt > 0.1:
            boxes.append((idx, l, bt, r, t))
    if not boxes:
        return [(a, b)]
    # 작은 문장부호(따옴표·쉼표·마침표·하이픈·글머리 점)는 글자 상자가 줄 높이의 일부라 위아래로
    #   떠 있다. 그 상자끼리 견주면 같은 줄이 갈린다 — 실측 한/글 PDF: '활용형’,'의 '’'(위)와
    #   ','(아래) 중심이 7pt 벌어져 쉼표가 다른 줄로 떨어지고 다른 자리에 붙었다('‘제도 활용형’|
    #   ‘보호망…' · '수급비|,|.'). 그래서 줄의 보통 글자 높이(중앙값)의 절반이 안 되는 상자는
    #   기준으로 쓰지 않는다(첨자처럼 — 자르지도, 기준을 바꾸지도 않는다).
    #   ⚠ 그 작은 글자가 **어느 줄의 것인지**는 따로 가른다 — 보통 글자에서 줄이 바뀌면, 그 앞의
    #   작은 글자 가운데 앞 글자보다 **왼쪽으로 되돌아갔거나**(새 줄 머리의 글머리 '-'·'∙') 세로로
    #   **새 줄 높이 안·앞줄 높이 밖**인 것(표의 옆 칸 글머리 '목적과 성과|• 자동화할')부터 새
    #   줄이다. 아니면 앞줄 꼬리다(닫는 따옴표 뒤 ','). 이걸 안 하면 글머리가 앞줄 끝에 붙는다
    #   ('경험함. -').
    small = 0.5 * sorted(t - bt for _i, _l, bt, _r, t in boxes)[len(boxes) // 2]
    rows = []
    start = a
    prev = None          # (중심 y, 높이, 글자 크기, 아래, 위) — 마지막 보통 글자
    pend = []            # 마지막 보통 글자 뒤의 작은 글자 [(번호, 왼쪽으로 되돌아갔나, 중심 y)]
    last_l = last_r = None
    for idx, l, bt, r, t in boxes:
        back = last_r is not None and l < last_l and l < last_r - 1.0
        last_l, last_r = l, r
        hh = t - bt
        c = (bt + t) / 2.0
        if hh < small:
            pend.append((idx, back, c))
            continue
        fs = _font_size(h, idx)
        if prev is not None:
            pc, ph, pfs, pb, pt = prev
            if fs > 0 and pfs > 0 and fs < 0.8 * pfs:
                # 위·아래 첨자('kg/m³'·'CO₂') — 글자가 작고 떠 있을 뿐 같은 줄이다. 자르지
                #   않고, 기준(prev)도 바꾸지 않는다(첨자 뒤 본문이 첨자 기준으로 잘리지 않게).
                #   실측 한/글 PDF: '840.0kg/m|3 기준을'로 잘려 한글 원고와 글이 달라졌다.
                pend = []
                continue
            if abs(c - pc) > 0.7 * max(ph, hh):
                cut = next((pi for pi, pbk, sc in pend
                            if pbk or (bt <= sc <= t and not pb <= sc <= pt)), idx)
                rows.append((start, cut))
                start = cut
        prev = (c, hh, fs, bt, t)
        pend = []
    rows.append((start, b))
    return rows


def _union_rect(tp, start: int, count: int):
    try:
        k = tp.count_rects(start, count)
    except Exception:
        return None
    best = None
    for i in range(k):
        try:
            l, b, r, t = tp.get_rect(i)
        except Exception:
            continue
        if best is None:
            best = [l, b, r, t]
        else:
            best[0] = min(best[0], l)
            best[1] = min(best[1], b)
            best[2] = max(best[2], r)
            best[3] = max(best[3], t)
    return tuple(best) if best else None


def _drop_running_heads(lines: list, stats: dict) -> list:
    """머리말·꼬리말 — 같은 자리·같은 글(숫자 무시)이 3쪽 이상이면 첫 등장만 남긴다.

    자리는 왼쪽 끝 **또는** 오른쪽 끝으로 맞춘다 — 오른쪽 정렬 꼬리말('PART 4 … 183')은
    쪽 번호 글자 폭에 따라 왼쪽 끝이 흔들려 왼쪽 끝만 보면 3쪽이 안 모인다.
    """
    by_key = {}
    for ln in lines:
        if ln.h <= 0:
            continue
        body = re.sub(r"\d+", "#", ln.text)
        bottom = round(ln.bottom / 2.0)
        ln.key = (("L", round(ln.left / 2.0), bottom, body),
                  ("R", round(ln.right / 2.0), bottom, body))
        for k in ln.key:
            by_key.setdefault(k, set()).add(ln.page)
    first_page = {}
    for k, pages in by_key.items():
        if len(pages) >= _REPEAT_PAGES:
            first_page[k] = min(pages)
    if not first_page:
        stats["running_heads"] = 0
        return lines
    kept, dropped = [], 0
    for ln in lines:
        fps = [first_page[k] for k in (ln.key or ()) if k in first_page]
        fp = min(fps) if fps else None
        if fp is not None and ln.page != fp:
            dropped += 1
            continue
        if fp is not None:
            ln.head = True      # 남긴 첫 등장 — 본문과 잇지 않는다(실측 'PART 3 … 121연구와')
        kept.append(ln)
    stats["running_heads"] = dropped
    return kept


def _edge_clusters(rights, min_hits) -> list:
    rights = sorted(rights)
    edges = []
    i = 0
    while i < len(rights):
        j = i
        while j + 1 < len(rights) and rights[j + 1] - rights[i] <= 1.5:
            j += 1
        if j - i + 1 >= min_hits:
            edges.append((rights[i] + rights[j]) / 2.0)
        i = j + 1
    return edges


def _mark_full(lines: list):
    """'칸 오른쪽 끝까지 찬 줄' 표시 — 같은 오른쪽 끝을 가진 줄이 3개 이상인 x가 칸 끝이다.

    칸 끝은 쪽마다 찾고, 문서 전체(같은 면 자리)에서도 찾는다 — 본문이 몇 줄 안 되는 쪽
    (그림·표가 대부분인 쪽)은 그 쪽만으로는 3개가 안 모여 칸을 채운 줄을 놓친다(실측 한/글
    PDF — '온/오|프라인'이 끊겼다). 문서 전체 칸 끝은 **여러 쪽에서**
    되풀이될 때만 믿는다(한 쪽의 표 칸 끝이 번지지 않게).
    ⚠ 짧은 줄은 끝이 우연히 겹쳐도 칸을 채운 줄이 아니다(오른쪽 정렬한 저자 이름 등) —
      폭이 글자 10자 이상인 줄만 센다.
    """
    groups = {}
    by_panel = {}
    for ln in lines:
        if ln.h > 0 and ln.width >= _FULL_MIN_W * ln.h:
            groups.setdefault((ln.page, ln.panel), []).append(ln)
    local = {}
    for key, cand in groups.items():
        edges = _edge_clusters([l.right for l in cand], _EDGE_MIN_HITS)
        local[key] = edges
        for e in edges:
            by_panel.setdefault(key[1], []).append(e)
    # 쪽별 칸 끝이 여러 쪽에서 같은 자리에 되풀이되고, 그 면 자리의 넓은 줄 가운데 상당수
    # (_DOC_EDGE_SHARE 이상)가 거기서 끝나야 문서의 칸 끝이다 — 장 표지처럼 되풀이되는
    # 짧은 배치(두 줄이 우연히 같은 폭)가 본문 칸 끝 행세를 하지 않게.
    doc_edges = {}
    for pn, es in by_panel.items():
        wide = [l.right for key, cand in groups.items() if key[1] == pn for l in cand]
        need = max(_EDGE_MIN_HITS, _DOC_EDGE_SHARE * len(wide))
        doc_edges[pn] = [e for e in _edge_clusters(es, _DOC_EDGE_PAGES)
                         if sum(1 for r in wide if abs(r - e) <= 1.5) >= need]
    for key, cand in groups.items():
        edges = local[key] + doc_edges.get(key[1], [])
        if not edges:
            continue
        for ln in cand:
            tol = max(1.5, _EDGE_TOL * ln.h)
            hit = next((e for e in edges if abs(ln.right - e) <= tol), None)
            # 문서 여러 쪽에 되풀이되는 칸 끝은 우연이 아니다 — `_overrun`으로 깎지 않는다(실측
            #   한/글 PDF 고독사: 본문 칸 끝 줄이 같은 왼쪽 끝의 넓은 표 줄 때문에 '네 가지|로'로 끊겼다).
            docwide = hit is not None and any(abs(hit - e) <= 1.5 for e in doc_edges.get(key[1], ()))
            if hit is not None and (docwide or not _overrun(ln, hit, cand, tol)):
                ln.full = True


def _overrun(ln, edge: float, cand: list, tol: float) -> bool:
    """edge가 ln의 칸 끝이 아닌가 — 같은 자리에서 시작한 줄이 그보다 **더 많이** 멀리 나간다.

    칸 끝은 그 칸 글이 닿는 가장 먼 자리다. 한자처럼 폭이 고른 글자는 길이가 같은 이름들이
    우연히 같은 자리에서 끝나 칸 끝 행세를 한다(실측 한/글 PDF 표의 기관명 칸 — 한자
    병기 '(…研究所)' 셋이 469.4에서 끝나 칸을 채운 줄로 읽혀 다음 칸 기관명과 붙었다).
    같은 자리에서 시작한 줄 가운데 거기서 멈춘 줄보다 더 나간
    줄이 많으면 칸 끝이 아니다. 본문 칸은 칸 끝을 넘는 줄이 없다(쪽 폭 표만 몇 줄 넘는다).
    ⚠ '같은 자리'는 1.5pt 안이다 — 글자 반 높이까지 넓히면 본문 첫 줄 들여쓰기(81.5)와 인용
      단락 이어진 줄(83.5)이 한 자리로 묶여, 더 좁은 인용 단락의 칸 끝 줄이 끊겼다(실측 한/글
      PDF 면담 인용 '장학|금도').
    """
    tl = 1.5
    at = beyond = 0
    for l in cand:
        if abs(l.left - ln.left) > tl:
            continue
        if abs(l.right - edge) <= tol:
            at += 1
        elif l.right > edge + tol:
            beyond += 1
    return beyond > 0 and beyond >= at


def _adjacent(a, b) -> bool:
    """b가 a 바로 아래 줄(같은 글상자)인가."""
    if a.page != b.page or a.panel != b.panel or a.h <= 0 or b.h <= 0:
        return False
    hm = max(a.h, b.h)
    if abs(a.h - b.h) > _SIZE_TOL * hm:
        return False
    gap = a.bottom - b.top
    if gap < _GAP_MIN * hm or gap > _GAP_MAX * hm:
        return False
    return b.left < a.right and b.right > a.left


def _build_blocks(lines: list) -> list:
    """pdfium 순서로 훑으며 세로로 이어진 줄을 글상자로 묶는다."""
    blocks = []
    cur = None
    for ln in lines:
        if cur is not None and _adjacent(cur.lines[-1], ln):
            cur.lines.append(ln)
            continue
        if cur is not None:
            cur.finish()
        cur = _Block(ln)
        blocks.append(cur)
    if cur is not None:
        cur.finish()
    return blocks


def _order_blocks(blocks: list) -> list:
    """쪽 → 면(왼쪽 면 먼저) → 구획 → 칸 → 위에서 아래로.

    칸: 한 면의 **좁은** 글상자(본문 폭의 60% 미만)들의 가로 범위가 서로 겹치지 않는 묶음으로
    갈리면 다단이다. 여러 칸에 걸치는 넓은 글상자(제목·초록·칸을 가로지르는 그림 캡션)는
    칸을 합치지 않고 **구획 경계**가 된다 — 경계 위 구획을 칸 순서로 다 읽은 뒤 경계, 그다음
    아래 구획. ⚠ 넓은 글상자를 칸 계산에 넣으면 그림 하나가 2단을 한 칸으로 합쳐 왼쪽·오른쪽
    칸 글상자가 높이순으로 뒤섞인다(실측 2단 논문 9쪽 — 문단 이음이 엉뚱한 칸을 끌어 붙였다).
    """
    by_pp = {}
    for i, bk in enumerate(blocks):
        by_pp.setdefault((bk.page, bk.panel), []).append((i, bk))
    out = []
    for key in sorted(by_pp):
        items = by_pp[key]
        cols = _body_columns([bk for _i, bk in items])
        if cols is None:
            # 다단 본문이 아니다 — 가로 범위가 겹치는 글상자를 모두 한 칸으로 합친다.
            cols = _merge_spans(bk for _i, bk in items)
            for _i, bk in items:
                bk.col = next((ci for ci, (l, r) in enumerate(cols)
                               if l <= bk.left < r + 0.01), 0)
            items.sort(key=lambda t: (t[1].col, -round(t[1].top, 1), t[1].left, t[0]))
            if len(cols) > 1:
                _mark_grid([bk for _i, bk in items])
            out.extend(bk for _i, bk in items)
            continue
        spanning = set()
        for _i, bk in items:
            ov = [min(bk.right, r) - max(bk.left, l) for l, r in cols]
            hits = sum(1 for (l, r), o in zip(cols, ov)
                       if o > 0 and o >= min(20.0, 0.25 * (r - l)))
            bk.col = max(range(len(cols)), key=lambda c: ov[c])
            if hits >= 2:
                spanning.add(id(bk))
        span_tops = [bk.top for _i, bk in items if id(bk) in spanning]

        def sort_key(t, span_tops=span_tops, spanning=spanning):
            # 구획 번호 = 위에 있는 경계 수. 경계 자신은 자기를 세어 **자기 아래 구획의 머리**에 선다.
            _i, bk = t
            if id(bk) in spanning:
                k = sum(1 for st in span_tops if st >= bk.top - 0.01)
                return (k, 0, 0, -round(bk.top, 1), bk.left, _i)
            above = sum(1 for st in span_tops if st > bk.top + 0.01)
            return (above, 1, bk.col, -round(bk.top, 1), bk.left, _i)

        items.sort(key=sort_key)
        sections = {}
        for t in items:
            if id(t[1]) not in spanning:
                sections.setdefault(sort_key(t)[0], []).append(t[1])
        for bs in sections.values():
            _mark_grid(bs)
        out.extend(bk for _i, bk in items)
    return out


def _mark_grid(bs) -> None:
    """한 구획(같은 면 · 칸을 가로지르는 글상자 사이)의 칸 글상자 가운데 **표 칸**에 `grid`를 단다.

    표 칸은 옆 칸 글상자와 **행으로 맞물린다** — 위 끝이 같거나(위 맞춤) 세로 가운데가 같다
    (가운데 맞춤 — 두 줄 칸과 네 줄 칸이 한 행). 맞물린 글상자가 구획에 `_GRID_MIN` 이상이면
    그 글상자들을 표 칸으로 본다. 2단 본문은 칸 머리 한 쌍만 맞물린다(실측 한/글 PDF 2단
    논문 14쪽 — 쪽마다 1, 표가 섞인 쪽도 본문 구획은 1).
    ⚠ 2칸 표는 폭이 비슷한 '2단 본문'으로 읽힌다(`_body_columns`). 그대로 두면 오른쪽 칸 마지막
      칸이 칸 끝까지 찬 줄로 끝날 때 다음 쪽 **왼쪽 칸 첫 칸**을 끌어다 붙인다(실측 한/글 PDF
      보고서 47→48쪽 — 한자 병기로 끝난 기관명 칸 '(…)'과 다음 쪽 과제명 칸이 붙어 없는
      띄어쓰기 카드가 났다).
    """
    by_col = {}
    for bk in bs:
        by_col.setdefault(bk.col, []).append(bk)
    if len(by_col) < 2:
        return
    hits = []
    for bk in bs:
        h = bk.lines[0].h
        if h <= 0:
            continue
        mid = (bk.top + bk.bottom) / 2
        tol = _ROW_TOL * h
        if any(abs(o.top - bk.top) <= tol or abs((o.top + o.bottom) / 2 - mid) <= tol
               for c in (bk.col - 1, bk.col + 1) for o in by_col.get(c, ())):
            hits.append(bk)
    if sum(1 for bk in hits if bk.col > min(by_col)) >= _GRID_MIN:
        for bk in hits:
            bk.grid = True


def _merge_spans(blocks) -> list:
    cols = []
    for l, r in sorted((bk.left, bk.right) for bk in blocks):
        if cols and l < cols[-1][1]:
            cols[-1][1] = max(cols[-1][1], r)
        else:
            cols.append([l, r])
    return cols


def _body_columns(blocks):
    """다단 본문의 칸 [(왼쪽, 오른쪽)…] — 다단이 아니면 None.

    칸은 **세 줄 이상인 좁은 글상자**로만 잡는다. 한 줄짜리(그림 캡션·표 라벨)는 칸 사이
    여백을 가로지르기 일쑤라 넣으면 칸이 합쳐진다. 칸이 둘 이상이고 폭이 서로 비슷하며
    (20% 이내) 칸마다 여섯 줄 이상 있을 때만 다단으로 본다 — 표의 라벨·내용 칸처럼 폭이
    다른 묶음은 다단이 아니다(예전처럼 높이순으로 읽는다).
    """
    x0 = min(bk.left for bk in blocks)
    x1 = max(bk.right for bk in blocks)
    narrow = 0.6 * (x1 - x0)
    body = [bk for bk in blocks if bk.width < narrow and len(bk.lines) >= 3]
    cols = _merge_spans(body)
    if len(cols) < 2:
        return None
    widths = [r - l for l, r in cols]
    if max(widths) > 1.2 * min(widths):
        return None
    for l, r in cols:
        if sum(len(bk.lines) for bk in body if l <= bk.left < r) < 6:
            return None
    return cols


def _terminal(text: str) -> bool:
    return bool(_TERMINAL_RE.search(text) or _LEADER_RE.search(text))


def _ended(a) -> bool:
    """줄 a에서 항목이 끝났는가 — 문장 끝·점선 차례(`_terminal`) 또는 표 행·탭 차례(`_wide_gap`)."""
    return _terminal(a.text) or a.gapped


def _indented(a, b, blk_left: float) -> bool:
    """b가 **새 문단의 들여 쓴 첫 줄**인가.

    ⚠ 앞줄(a)과 글상자 왼쪽 끝 **둘 다**보다 들어가야 한다. 글상자 왼쪽 끝만 보면 그림·
      장식 첫 글자를 피해 함께 들어간 줄들('R1은 세계|의 시선을' — 둘 다 56pt 안쪽)이
      전부 새 문단으로 읽혀 낱말이 끊긴다(실측 조판 책 실파일 7쪽).
    """
    m = _INDENT * b.h
    return b.left > a.left + m and b.left > blk_left + m


def _join_in_block(a, b, blk_left: float) -> str:
    """같은 글상자 안의 두 줄 사이 — " "(공백) · ""(바로 이음) · "\\n"(문단 끝)."""
    if a.head or b.head or _BULLET_RE.match(b.text):
        return "\n"
    indented = _indented(a, b, blk_left)
    if a.trail:
        # 공백 자리에서 줄이 바뀌었다. 문장이 끝났고 다음 줄이 들여 시작하면 새 문단.
        return "\n" if (indented and _ended(a)) else " "
    if a.full and not _ended(a):
        # 칸 끝에서 낱말 중간에 넘어간 줄. ⚠ 여기서는 들여쓰기를 보지 않는다 — 글머리
        #   문단('□ 본 연구는 … 개|발하려는')은 둘째 줄부터 글머리 뒤에 맞춰 들어가므로
        #   (내어쓰기) 들여쓰기를 새 문단으로 읽으면 낱말이 끊긴다(한/글 PDF 실파일 고독사 7쪽).
        #   칸을 채운 줄이 문장 중간에서 끝났다는 것이 더 강한 증거다.
        return _wrap_sep(a, b)
    return "\n"


def _font_break(a, b) -> bool:
    """두 줄의 주 글꼴이 다른가 — 제목 줄이 우연히 칸 끝까지 찬 경우를 가른다.

    실측(한/글 PDF 2단 논문): 장 제목('2.3.6. 기타 요인(… 배출 등)' — 돋움)이 칸 끝에 닿아
    다음 본문 줄('일반적으로 …' — 바탕)과 붙었다('등)일반적으로' → 없는 띄어쓰기 카드).
    """
    return a.font is not None and b.font is not None and a.font != b.font


_ASCII_ALPHA = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")
_ASCII_ALNUM = _ASCII_ALPHA | frozenset("0123456789")


def _wrap_sep(a, b) -> str:
    """칸을 채운 줄 a(끝 공백 없음) 뒤에 b를 이을 때의 구분 — "" · " " · "\\n".

    · 주 글꼴이 바뀌면 문단이 바뀐 것이다("\\n" — `_font_break`).
    · 영문 낱말 사이(a가 영문자로 끝나고 b가 영문자·숫자로 시작)는 띄어 쓴다(" "). 영문은
      낱말 단위로 줄을 바꾸고(한/글 기본), 낱말을 자르면 하이픈이 남는다(U+FFFE — 조판 책).
      한/글 PDF는 그 자리에 줄 끝 공백을 남기지 않았다(실측 참고문헌 'Business|logistics').
    · a가 첨자로 끝나면 증거가 없다("\\n") — 첨자 뒤에서는 pdfium이 줄 끝 공백을 남기지
      않았다('kg/m³|기준을'은 띄어 쓴 자리지만 'CO₂|를'이면 붙은 자리 — 글자만으로 못 가른다).
    · 그 밖에는 낱말 중간에서 넘어간 것으로 보고 바로 잇는다("").
    """
    if _font_break(a, b) or a.tail_small:
        return "\n"
    if a.text and b.text and a.text[-1] in _ASCII_ALPHA and b.text[0] in _ASCII_ALNUM:
        return " "
    return ""


def _para_head(bk):
    """글상자 bk의 마지막 문단의 첫 줄."""
    ls = bk.lines
    k = len(ls) - 1
    while k > 0 and _join_in_block(ls[k - 1], ls[k], bk.left) != "\n":
        k -= 1
    return ls[k]


def _continues(a) -> bool:
    """글상자의 마지막 줄이 다음 글상자로 이어지는가(칸 끝까지 찼고 문장이 안 끝남)."""
    return a.full and not a.head and not _ended(a)


def _frame_index(blocks) -> dict:
    """{(쪽, 면): (첫 글상자 번호, [(왼쪽 끝, 폭)…])} — 끊긴 문단의 이어질 자리를 판정할 재료.

    `idx[None]`은 {(쪽, 면): 글이 있는 다음 (쪽, 면)} — 읽는 순서상 바로 다음 면.
    """
    idx = {}
    for j, bk in enumerate(blocks):
        key = (bk.page, bk.panel)
        if key not in idx:
            idx[key] = (j, [])
        idx[key][1].append((bk.left, bk.width))
    keys = sorted(idx)
    idx[None] = {k: (keys[n + 1] if n + 1 < len(keys) else None) for n, k in enumerate(keys)}
    return idx


def _pull_target(blocks, used, i, x, frames=None) -> int:
    """x(끊긴 글상자)의 문단이 이어질 글상자 번호 — 없으면 -1.

    이어질 후보는 **같은 크기 글자의 본문 글상자**다:
      · 같은 면에서 바로 아래(문단 마지막 한 줄만 따로 떨어진 경우 — 폭이 짧다), 또는
      · 폭이 같은 글상자(다음 면·다음 쪽의 같은 본문 틀), 또는
      · 다음 면의 **맨 위 글상자**로, 그 면에 x와 폭이 같은 본문 틀이 같은 왼쪽 끝에 있는 것
        (문단의 마지막 한 줄만 넘어간 경우 — 실측 조판 책 실파일 13→14쪽 '시범사업의 목|표는').
    크기나 폭이 다른 글상자(표·상자·제목·쪽 번호)는 건너뛴다. 처음 만난 본문 후보가 들여
    시작하거나 글머리로 시작하면 x의 문단은 거기서 끝난 것이다(-1) — 그 뒤를 더 뒤지면
    엉뚱한 문단을 끌어 붙인다.
    표 칸(`_mark_grid`)은 잇지도 이어 받지도 않는다 — 칸 글은 칸 안에서 끝난다.
    """
    if x.grid:
        return -1
    a = x.lines[-1]
    for j in range(i + 1, min(len(blocks), i + 1 + _PULL_WINDOW)):
        if j in used:
            continue
        y = blocks[j]
        if y.page > x.page + 1:
            return -1       # 문단은 쪽 하나를 건너뛰지 않는다(그림 한 쪽 통째는 드물다)
        if frames is not None:
            nk = frames[None].get((x.page, x.panel))
            if nk is not None and (y.page, y.panel) > nk:
                # 문단은 **면 하나를 통째로** 건너뛰지 않는다 — 펼침면 왼쪽 면 끝 문단의 다음은
                #   오른쪽 면이다. 오른쪽 면에서 못 찾았다고 다음 쪽까지 가면 엉뚱한 항목을
                #   끌어 온다(실측 조판 책 실파일 크레디트 쪽).
                return -1
        if y.grid:
            continue
        b = y.lines[0]
        if b.head or b.h <= 0 or abs(b.h - a.h) > 0.12 * max(a.h, b.h):
            continue
        if _font_break(a, b):
            continue        # 다른 글꼴(제목·상자 글)은 이어질 본문이 아니다
        same_panel = y.page == x.page and y.panel == x.panel
        tol_x = max(_INDENT * b.h, 6.0)
        below = (same_panel
                 and (abs(b.left - x.left) <= tol_x or abs(b.left - a.left) <= tol_x)
                 and 0 <= a.bottom - b.top <= 3.0 * a.h)
        # ⚠ '같은 폭'은 **다른 칸·다른 면·다른 쪽**에서만 증거다. 같은 칸 안에서 폭이 같은
        #   글상자는 대개 표의 다른 행이다(실측 — 표 칸 '재인식시키|이미지 예시' 오결합).
        #   같은 면의 다음 칸(2단 논문의 왼쪽 칸 끝 → 오른쪽 칸 위)은 이어진다.
        other_col = not same_panel or y.left >= x.right - tol_x
        similar = x.width > 0 and abs(y.width - x.width) <= _PULL_WIDTH * x.width
        if (same_panel and not below and not other_col and similar
                and b.top < a.bottom):
            # 같은 칸 아래쪽의 같은 틀 본문 — x의 문단은 그 앞에서 끝났다. 더 뒤지면 다음 쪽
            # 글상자를 엉뚱하게 끌어 온다(실측 한/글 PDF — 같은 쪽 다음 '□' 문단을 건너뛰고
            # 다음 쪽 첫 글상자를 붙였다).
            return -1
        same_frame = other_col and similar
        first_next = False
        if not (below or same_frame) and not same_panel and frames is not None and x.width > 0:
            first_j, shapes = frames.get((y.page, y.panel), (-1, ()))
            first_next = first_j == j
            # ⚠ 넘어간 문단 조각은 원래 틀보다 **넓을 수 없다**. 다음 쪽 맨 위의 표 캡션은
            #   본문 칸과 왼쪽 끝이 같아도 쪽 폭이다(실측 한/글 PDF 2단 논문 — '최대허용 혼|
            #   Table 2. …|합치는': 캡션을 끌어다 낱말 가운데 끼웠다).
            same_frame = (first_next and y.width <= x.width * (1.0 + _PULL_WIDTH)) and any(
                abs(l - y.left) <= 3.0 and abs(w - x.width) <= _PULL_WIDTH * x.width
                for l, w in shapes)
        hanging = _hanging_continuation(x, b, tol_x) and y.panel == x.panel
        if not (below or same_frame or (first_next and hanging)):
            continue
        if _BULLET_RE.match(b.text):
            return -1
        # 들여쓰기는 같은 면이면 x의 왼쪽 끝, 다른 면이면 y 자신의 왼쪽 끝과 잰다.
        ref = min(y.left, x.left) if below else y.left
        if b.left > ref + _INDENT * b.h and not hanging:
            return -1
        return j
    return -1


def _hanging_continuation(x, b, tol_x: float) -> bool:
    """b가 x의 끊긴 **글머리 문단**('□ …')의 다음 줄 자리에서 시작하는가.

    글머리 문단의 둘째 줄부터는 글머리 뒤에 맞춰 들어가 있다(내어쓰기) — 들여쓰기를 새
    문단으로 읽으면 다음 쪽으로 넘어간 줄이 끊긴다(실측 한/글 PDF '구성(안)을 제|안하여',
    '추진 전략에|대한 아이디어'). 쪽 틀이 같은 면 자리끼리만 쓴다(좌표를 그대로 비교한다).
    """
    head = _para_head(x)
    return bool(_BULLET_RE.match(head.text)) and (
        head.left + 0.5 * tol_x <= b.left <= head.left + 3.0 * b.h)


def _assemble(blocks, chars_by_page, n_pages, stats) -> PdfText:
    out = []
    pg, cs, ce = array("i"), array("i"), array("i")

    def put_line(ln):
        raw = chars_by_page[ln.page]
        for s, e in ln.parts:
            if s < 0:                   # 꼬리표와 본문 사이 만든 공백(_label_row)
                put_sep(" ")
                continue
            put_chars(raw, ln.page, s, e)

    def put_chars(raw, page, s, e):
        for idx in range(s, e):
            ch = raw[idx]
            if ch == "￾":           # pdfium의 하이픈 표지('Quasi￾Direct')
                ch = "-"
            elif ch in "\t 　":
                ch = " "
            elif ch < " ":
                ch = " "
            out.append(ch)
            pg.append(page)
            cs.append(idx)
            ce.append(idx + 1)

    def put_sep(sep, ln=None):
        if not sep:
            return
        if sep == " " and ln is not None and ln.trail_idx >= 0:
            out.append(" ")
            pg.append(ln.page)
            cs.append(ln.trail_idx)
            ce.append(ln.trail_idx + 1)
            return
        out.append(sep)
        pg.append(-1)
        cs.append(-1)
        ce.append(-1)

    n_word_join = n_pull = 0
    used = set()
    frames = _frame_index(blocks)
    i = 0
    first = True
    while i < len(blocks):
        if i in used:
            i += 1
            continue
        used.add(i)
        bk = blocks[i]
        if not first:
            put_sep("\n")
        first = False
        cur_i = i
        while True:
            ls = bk.lines
            for k, ln in enumerate(ls):
                put_line(ln)
                if k + 1 < len(ls):
                    sep = _join_in_block(ln, ls[k + 1], bk.left)
                    if sep == "":
                        n_word_join += 1
                    put_sep(sep, ln)
            last = ls[-1]
            if not _continues(last):
                break
            j = _pull_target(blocks, used, cur_i, bk, frames)
            if j < 0:
                break
            used.add(j)
            n_pull += 1
            put_sep(" " if last.trail else _wrap_sep(last, blocks[j].lines[0]), last)
            bk = blocks[j]
            cur_i = j
        i += 1

    stats["word_joins"] = n_word_join
    stats["block_joins"] = n_pull
    text, pg, cs, ce = _nfc_with_map(out, pg, cs, ce)
    return PdfText(text, n_pages, pg, cs, ce, stats)


def _attaches(ch: str) -> bool:
    """앞 글자에 붙어 하나로 합성될 수 있는 글자(결합 부호·한글 중성/종성 자모)."""
    o = ord(ch)
    return (unicodedata.combining(ch) != 0
            or 0x1160 <= o <= 0x11FF or 0xD7B0 <= o <= 0xD7FF)


def _nfc_with_map(chars, pg, cs, ce):
    """NFC 정규화 — 글자 출처 표를 함께 맞춘다.

    교정 파이프라인은 진입점에서 NFC로 통일한다(proofreading_worker [1] — 자모 분리
    텍스트가 사전 거짓 미탐을 낸 사고). 여기서 미리 맞춰 두면 그 정규화가 무연산이
    되어 위치가 어긋나지 않는다.
    """
    s = "".join(chars)
    if unicodedata.is_normalized("NFC", s):
        return s, pg, cs, ce
    out = []
    npg, ncs, nce = array("i"), array("i"), array("i")
    i, n = 0, len(chars)
    while i < n:
        j = i + 1
        while j < n and pg[j] == pg[i] and _attaches(chars[j]):
            j += 1
        seg = unicodedata.normalize("NFC", "".join(chars[i:j]))
        e = max(ce[k] for k in range(i, j))
        for ch in seg:
            out.append(ch)
            npg.append(pg[i])
            ncs.append(cs[i])
            nce.append(e)
        i = j
    return "".join(out), npg, ncs, nce


# ══════════════════════════════════════════════════════════════════════════
# 편집기 자리 어댑터 — 분석 워커가 HwpEditor와 같은 손잡이로 쓴다
# ══════════════════════════════════════════════════════════════════════════
class PdfSourceEditor:
    """`core.HwpEditor` 팩토리가 `.pdf`에 돌려주는 **읽기 전용** 편집기.

    분석 워커([1] 추출 · [9.5] 문서 대조)와 적용 워커(쪽 번호)가 한/글 편집기와 같은
    호출(open/get_text/verify_originals/locate_originals/close)로 쓴다. 글자를 바꾸는
    호출(apply_corrections·insert_memos·save_as)은 **없다** — PDF 원본은 PDF 주석과
    정오표만 만든다(설정 화면이 결과물을 잠근다).
    """

    def __init__(self, file_path: str, logger=None, **_kw):
        self.file_path = file_path
        self.logger = logger
        self.doc = None
        self.last_page_count = None
        self.last_note_lines = []
        self.last_footnote_lines = []
        self.last_linebreaks = 0

    def open(self):
        self.doc = extract_cached(self.file_path)
        self.last_page_count = self.doc.page_count
        st = self.doc.stats
        if self.logger:
            self.logger(f"  [PDF] 판독 {self.doc.page_count}쪽 · 낱말 중간 줄바꿈 이음 "
                        f"{st.get('word_joins', 0)}곳 · 쪽·글상자 건너 이음 "
                        f"{st.get('block_joins', 0)}곳")
            if st.get("running_heads"):
                self.logger(f"  [PDF] 머리말·꼬리말 반복 {st['running_heads']}줄 제외 "
                            "· 첫 등장만 교정")

    def get_text(self) -> str:
        return self.doc.text if self.doc else ""

    def verify_originals(self, originals: list) -> dict:
        t = self.get_text()
        return {o: (o in t) for o in originals}

    def locate_originals(self, originals: list, budget: int = None) -> dict:
        """{원문: [PDF 물리 쪽(1-based) — 문서 등장 순]} — 한/글 편집기와 같은 호출 모양.

        판독본 안에서 세므로 순식간이다 — 한/글의 등장당 비용 예산(`budget`)은 쓰지 않는다.
        """
        del budget
        return self.doc.pages_by_original(originals) if self.doc else {}

    def close(self):
        pass
