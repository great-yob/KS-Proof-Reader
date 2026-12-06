"""
ui/workers/apply_worker.py — HWP 교정 적용 QThread 워커
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
수락된 교정 항목을 HWP 문서에 적용하고 교정본/정오표를 생성.
"""

import os
import re
import threading
import unicodedata
from array import array

from PySide6.QtCore import QThread, Signal

from core import Correction, HwpEditor
from core import pdf_source
from core.models import HL_DICT, occurrence_skipped


# ══════════════════════════════════════════════════════
# ▌브리지 치환 루프의 평문 재현 — 적용 계획(`ApplyWorker._plan_by_replay`) 전용
# ══════════════════════════════════════════════════════
# ★한/글 찾기는 영문 대소문자를 구분하지 않는다(실측 2026-10-17: 'AI'로 찾으면 'ai'까지
#   2,101곳 — 추출문에서 대소문자를 가려 세면 2,061곳). 검수 패널은 가려 세므로, 재현할 때는
#   찾기 쪽만 한/글처럼 접는다. 글자 수가 바뀌지 않는 ASCII만 접는다(위치가 어긋나면 안 된다).
_ASCII_FOLD = str.maketrans({chr(c): chr(c + 32) for c in range(65, 91)})

# 브리지가 찾기·치환 문자열에서 지우는 글자 — `hwp_bridge_worker._INVISIBLE_RE`와 **같은
#   집합**이어야 한다(그쪽을 바꾸면 여기도). 브리지 모듈은 win32com을 들여와 import할 수 없다.
_BRIDGE_INVISIBLE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e\u200b-\u200f"
    "\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0]")


def _bridge_text(s: str) -> str:
    """브리지 `apply`가 실제로 찾고 넣는 문자열(`\\n`→`\\r` 뒤 `_clean`). 개행은 추출문처럼 `\\n`."""
    s = unicodedata.normalize("NFC", (s or "").replace("\n", "\r"))
    return _BRIDGE_INVISIBLE.sub("", s).strip().replace("\r", "\n")


class _BridgeReplay:
    """추출 텍스트 위에서 브리지 치환 루프(`hwp_bridge_worker.HwpBridge.apply`)를 그대로 돈다.

    글자마다 출처를 들고 다닌다 — 원문 위치(≥0) 또는 그 글자를 넣은 교정의 꼬리표(<0).
    그래야 매치가 '원문에 원래 있던 등장'인지 '앞 교정이 만든 글자'인지 가를 수 있다.
    ⚠ 브리지 루프의 규칙을 바꾸면 여기도 같이 바꿀 것 — 긴 원문 우선(호출부)·문서 처음부터
      순차 찾기·건너뛴 매치 뒤에서 재개·패스마다 이전 건너뜀 재소비(reskip)·자기 재매칭
      항목은 단일 패스·상한 둘.
    """

    _MAX_PASSES = 8           # 브리지 apply의 _MAX_PASSES
    _MAX_REPLACE = 1000       # HwpBridge._APPLY_MAX_REPLACE
    _MAX_MATCHES = 5000       # HwpBridge._APPLY_MAX_MATCHES

    def __init__(self, text: str):
        self.s = text
        self.sf = text.translate(_ASCII_FOLD)
        self.prov = array("l", range(len(text)))

    def scan(self, o: str, k: str, decide, tag: int):
        """원문 o를 교정문 k로 — **확정하지 않고** [(번호, 원문 위치|None, 치환?)]와 다음 상태를 낸다.

        decide(번호, 원문 위치|None) → 치환하면 True. 원문 위치는 매치가 앞 교정에 **한 글자도
        건드려지지 않은 원문 그대로**일 때만 주어진다(그 밖은 None).
        """
        s, sf, prov = self.s, self.sf, self.prov
        of, kf, n = o.translate(_ASCII_FOLD), k.translate(_ASCII_FOLD), len(o)
        self_matching = of in kf        # ⚠ 브리지와 같이 대소문자를 접어 판정한다(한/글 찾기와 같은 기준)
        count = skipped = 0
        out = []
        for _ in range(self._MAX_PASSES):
            if of not in sf:
                break
            pos, reskip, reps = 0, skipped, []
            while count - skipped < self._MAX_REPLACE and count < self._MAX_MATCHES:
                i = sf.find(of, pos)
                if i < 0:
                    break
                pos = i + n
                if reskip:                      # 이전 패스에서 건너뛴 매치 — 소비만 한다
                    reskip -= 1
                    continue
                a = prov[i]
                at = (a if a >= 0 and prov[i + n - 1] - a == n - 1
                      and min(prov[i:i + n]) >= 0 else None)
                hit = bool(decide(count, at))
                out.append((count, at, hit))
                count += 1
                if hit:
                    reps.append(i)
                else:
                    skipped += 1
            if reps:
                ps, pf, pp, last = [], [], array("l"), 0
                mark = array("l", [tag]) * len(k)
                for i in reps:
                    ps += (s[last:i], k)
                    pf += (sf[last:i], kf)
                    pp += prov[last:i]
                    pp += mark
                    last = i + n
                ps.append(s[last:])
                pf.append(sf[last:])
                pp += prov[last:]
                s, sf, prov = "".join(ps), "".join(pf), pp
            if self_matching or not reps:
                break
        return out, (s, sf, prov)

    def commit(self, state):
        self.s, self.sf, self.prov = state


class ApplyWorker(QThread):
    """교정 적용 백그라운드 워커"""

    progress = Signal(int, str)
    log_message = Signal(str)
    finished = Signal(dict)    # {"applied", "failed", "hwp_path", "errata_path", "fail_samples"}
    error    = Signal(str)
    # ★치명적이지 않은 문제(정오표 저장 실패·PDF 주석 실패 등) — **뒤이어 finished가 온다.**
    #   예전엔 이것도 `error`로 보냈는데, 받는 쪽(`MainWindow._on_error`)은 실패로 보고
    #   모달을 띄운 뒤 설정 화면으로 되돌린다. 그 모달의 중첩 루프 안에서 finished가 먼저
    #   처리돼 결과 화면이 그려졌다가, 모달을 닫는 순간 **설정 화면으로 튕겼다**
    #   (2026-10-16 감사 실측). 끝나는 신호(error)와 알리는 신호(warning)를 가른다.
    warning  = Signal(str)

    def __init__(self, file_path: str, corrections: list, options: dict,
                 occ_rows: list = None, known_pages: dict = None,
                 full_text: str = None, parent=None):
        super().__init__(parent)
        self.file_path   = file_path
        self.corrections = corrections
        self.options     = options
        # 검수 패널의 등장(occurrence)별 결정 — 정오표를 '등장 1곳 = 1행'으로 쓰기 위한
        #   유일한 진실 원천이다(ReviewPanel.get_occurrence_rows 주석 참조).
        #   None이면 교정 단위 정보만으로 재구성한다(구버전 호출 폴백).
        self.occ_rows    = occ_rows
        # ★검수 패널이 등장을 찾은 **바로 그 추출 텍스트**(원본 파일 기준) — 교정본 모드의
        #   skip 번호를 브리지 치환 루프 재현으로 정하는 데 쓴다(`_plan_by_replay`).
        #   없으면 종전 보정(`_plan_occurrences_legacy`)으로 간다.
        self.full_text   = full_text or ""
        # ★이미 떠 둔 쪽 번호({원문: [쪽, …]}) — **추가 산출물** 실행 전용.
        #   같은 원본 파일의 **같은 장면**에서 뜬 값이므로 다시 뜰 이유가 없다. 재수집은
        #   등장당 9ms(실측)의 순수 낭비이고, 더 나쁘게는 1차 실행의 정오표와 추가
        #   산출물의 정오표가 서로 다른 쪽을 적을 여지를 만든다(원본은 무변경이라
        #   달라질 리 없지만, 두 번 재는 순간 '다를 수 있는 값'이 된다).
        self.known_pages = known_pages or {}
        # 등장 좌표계 보정표 — `_plan_occurrences`가 채운다(교정본 모드에서만).
        self._occ_plan = {}
        # ★결과물 축 — "hwp" | "hwp_memo" | "errata" | "memo" | "pdf"
        #   (setup_panel `_output_mode`).
        #   ⚠ 구버전 옵션(`errata_only` bool)만 오는 호출도 살려 둔다 — 그 값은 "한글
        #     파일을 고치지 않는다"만 뜻하므로 'errata'로 해석한다.
        self.output_mode = self._resolve_mode(options)
        # 파생값 — 한글 파일 무수정 여부. 새 분기는 `output_mode`를 볼 것.
        self.errata_only = self.output_mode not in self.MODIFY_MODES
        # ★'교정본+메모' 추가 실행 — 입력 파일이 **이미 치환된 교정본**이라는 뜻.
        #   그 경우 치환 단계를 건너뛰고 메모만 단다(같은 자리를 두 번 고치지 않는다).
        self.source_is_corrected = bool((options or {}).get("source_is_corrected"))
        # ★원본이 PDF인가 — 그러면 글자를 바꾸거나 메모를 달 수 없다(읽기 전용 원본).
        #   만들 수 있는 결과물은 PDF 주석과 정오표뿐이다(`PDF_SOURCE_MODES`).
        self.source_pdf  = pdf_source.is_pdf(file_path)
        self._stop       = threading.Event()

    # 한글 본문 글자를 **실제로 바꾸는** 모드. `applied`·`_occ_plan`·S3/S4 재분류가
    #   전부 이 집합을 기준으로 갈린다 — 새 모드를 더할 땐 여기부터 볼 것.
    MODIFY_MODES = ("hwp", "hwp_memo")
    # 원본이 PDF일 때 만들 수 있는 결과물. 설정 화면이 이 밖의 카드를 잠그고, 여기서 한 번 더
    #   막는다(결과 화면 '결과물 추가'·옛 저장본 등 다른 길로 들어와도 원본을 건드리지 않게).
    PDF_SOURCE_MODES = ("pdf", "errata")

    @staticmethod
    def _resolve_mode(options: dict) -> str:
        mode = (options or {}).get("output_mode")
        if mode in ("hwp", "hwp_memo", "errata", "memo", "pdf"):
            return mode
        return "errata" if (options or {}).get("errata_only") else "hwp"

    def request_stop(self):
        """적용 취소 — HwpEditor가 배치 사이에서 감지해 중단한다.
        중단 시 교정본을 저장하지 않으므로 원본 파일은 변경되지 않는다."""
        self._stop.set()

    def run(self):
        try:
            self._execute()
        except Exception as exc:
            self.error.emit(f"적용 중 오류: {exc}")

    def _execute(self):
        log = self.log_message.emit

        # 수락된 항목 → 실제 교정(치환)과 검수 플래그를 분리.
        #   검수 플래그(source=="dict_flag")는 치환 후보가 없어 HWP를 수정하지 않는다(정오표 전용).
        #   단, 사용자가 검수 카드 값을 직접 고쳤다면(corrected != original) 더 이상 단순
        #   '검수'가 아니라 실제 교정이므로 본문에 적용한다.
        accepted = [c for c in self.corrections if c.get("status") == "accepted"]

        def _flag_only(c):
            return (c.get("source") == "dict_flag"
                    and c.get("corrected", "") == c.get("original", ""))

        real_corrections = [c for c in accepted if not _flag_only(c)]
        flag_accepted    = [c for c in accepted if _flag_only(c)]

        # ★결과물 축 — 'hwp'가 아니면 한글 파일을 **열되 고치지 않는다**.
        #   사용자가 설정에서 고르는 값이다(setup_panel `_output_mode` 주석 참조).
        #   ⚠ 과거엔 '한글 무수정' 상태가 '수락한 치환이 0건'일 때 우연히 도달했고,
        #     그래서 의도한 것인지 사고인지 구분할 수 없었다. 이제 둘은 다르다:
        #       output_mode != "hwp" → 사용자가 고른 산출물. 수락 교정은 '반영 필요'로 기록.
        #       real_corrections=0   → 그냥 고칠 게 없는 실행.
        mode = self.output_mode
        errata_only = self.errata_only
        if self.source_pdf and mode not in self.PDF_SOURCE_MODES:
            self.error.emit("PDF 원고로는 'PDF (주석)'과 '정오표'만 만들 수 있습니다.\n"
                            "한글 교정본·메모본은 한글(.hwp/.hwpx) 원고에서 만드세요.")
            return
        # 실제로 '치환'을 보낼 목록. 교정본 모드가 아니면 비운다 — `real_corrections`
        #   자체는 '수락한 실제 교정'이라는 뜻 그대로 두어야 집계·로그가 진실을 말한다.
        #   ⚠ 'hwp_memo' 추가 실행(source_is_corrected)은 입력이 이미 교정본이라
        #     치환을 다시 하지 않는다 — 메모만 단다.
        apply_targets = (real_corrections
                         if mode in self.MODIFY_MODES and not self.source_is_corrected
                         else [])
        # 메모·PDF 주석의 대상 — 치환은 안 하지만 '어디에 무엇을 적을지'는 같은 목록이다.
        #   ⚠ 검수 플래그(dict_flag)도 주석 대상에 넣는다. 고칠 말은 없어도 "여기 확인
        #     하세요"가 편집자에게 필요한 정보이고, 정오표에는 이미 '확인 필요'로 실린다.
        annot_targets = ((real_corrections + flag_accepted)
                         if mode in ("memo", "pdf", "hwp_memo") else [])

        # ★겹치는 교정의 **자리 단위 합성** — 네 산출물이 같은 문자열 하나를 말하게 한다.
        #   합성 값은 검수 화면이 만든 카드 값이고, 여기서는 흡수된 속 등장만 가린다.
        #   (mode와 무관하게 먼저 계산한다 — 정오표·메모·주석이 전부 이 결과를 쓴다.)
        self._composed, self._absorbed = self._compose_spots(real_corrections)
        if self._absorbed:
            n_comp = sum(1 for c in real_corrections
                         if c.get("_compose_base") not in (None, c.get("corrected", "")))
            log(f"  [합성] 겹치는 교정 {n_comp}건 · "
                f"흡수된 등장 {len(self._absorbed)}곳")

        # ★등장 좌표계 보정 — **교정본 모드에서만**(아래 `_plan_occurrences` 주석).
        self._occ_plan = (self._plan_occurrences(apply_targets)
                          if mode in self.MODIFY_MODES else {})

        correction_objs = [
            Correction(
                original  = c["original"],
                # ⚠ 겹침이 있으면 **합성 결과**로 한 번에 치환한다(_compose_spots).
                corrected = self._corrected_of(c),
                reason    = c.get("reason", ""),
                source    = c.get("source", "dict"),
                color     = c.get("color", HL_DICT),
                skip_occurrences = self._skip_for(c),
            )
            for c in apply_targets
        ]

        stats, detail = {}, []
        # ★결합 모드('교정본+메모')의 **메모 쪽** 결과. 치환 detail과 섞으면 정오표가
        #   같은 자리를 두 번 적는다 — 수치 집계에만 쓴다.
        memo_detail = []
        out_hwp = ""
        out_pdf = ""
        pdf_report = {}
        pages_by_original = {}

        # ── 쪽 번호 수집 ────────────────────────────────────────────────────
        #   정오표는 '등장 1곳 = 1행'이고 각 행의 좌표가 **한/글 쪽 번호**다.
        #
        #   ★쪽은 **치환 전 문서 한 장면**에서 통째로 뜬다. 브리지 apply도 매치 자리에서
        #   쪽을 곁다리로 기록하지만(occ_pages) 그 값을 쓰면 안 된다 — 치환이 진행되면서
        #   글자 수가 바뀌어 **뒤 페이지가 밀리기 때문**이다(실측 2026-08-05: 같은 낱말
        #   12곳이 치환 전 [3,3,3,4,4,7,8,9,14,14,14,15] → 치환 중 [… 9,10,15,15,15,16]).
        #   게다가 apply는 '긴 원문 우선' 순서라 밀림이 문서 순서와도 무관하게 섞인다.
        #   그래서 apply의 occ_pages는 **어느 등장이 실제로 치환됐는가(ok)** 판정에만 쓰고,
        #   쪽 숫자는 여기서 미리 뜬 것을 쓴다(못 뜬 자리만 occ_pages로 폴백).
        #
        #   비용은 등장당 9ms(실측) — 등장 2,000곳이면 ~20초. 예산(_LOCATE_BUDGET·
        #   _LOCATE_SECONDS)으로 상한이 걸려 있고, 소진되면 남은 항목의 쪽만 빈다.
        want_pages = bool(self.options.get("gen_errata", True))
        locate_targets, _seen_loc = [], set()
        for c in self.corrections:
            orig = c.get("original", "")
            if not orig or orig in _seen_loc:
                continue
            _seen_loc.add(orig)
            locate_targets.append(orig)

        # 추가 산출물 실행 — 1차 실행이 이미 뜬 쪽 번호를 그대로 쓴다(위 known_pages
        #   주석). 그러면 '정오표만' 추가는 한/글을 **아예 열지 않고** 끝난다.
        if want_pages and self.known_pages:
            pages_by_original = dict(self.known_pages)
            log(f"  [정오표] 쪽 번호 재사용 {len(pages_by_original)}건 "
                "· 원본이 그대로라 다시 찾지 않음")

        # ⚠ 검수 전용 실행(치환 0건)에서도 쪽 번호를 위해 HWP를 연다 — 그러지 않으면
        #   순수 검수 정오표만 쪽 칸이 통째로 비어 '기능이 고장난 것'처럼 보인다.
        #   메모·PDF 모드는 치환이 없어도 **항상** 열어야 한다(메모를 달고 PDF를 뽑는
        #   주체가 한/글이다).
        need_pages_scan = bool(want_pages and locate_targets and not pages_by_original)
        need_editor = (bool(apply_targets) or bool(annot_targets)
                       or mode == "pdf" or need_pages_scan)
        # 원고의 글자 스타일을 지키려고 빨강 대신 형광펜으로 표시한 자리 수.
        #   editor가 아예 만들어지지 않는 실행(정오표만 등)도 있어 여기서 미리 잡는다.
        style_marked_cnt = 0

        if need_editor:
            self.progress.emit(10, "PDF 원고 읽는 중…" if self.source_pdf
                               else "HWP 파일 열기 중…")
            editor = None
            try:
                editor = HwpEditor(self.file_path, logger=log)
                editor.open()
                log(f"  적용 대상 파일: {os.path.basename(self.file_path)}")

                # 쪽 번호 — 치환 **전** 문서에서 한 번에 뜬다(치환 없음·문서 무변경)
                if need_pages_scan and not self._stop.is_set():
                    self.progress.emit(12, f"쪽 번호 확인 중… ({len(locate_targets)}건)")
                    try:
                        locator = getattr(editor, "locate_originals", None)
                        if locator is not None:      # hwpx direct 백엔드엔 없다
                            pages_by_original = locator(locate_targets) or {}
                            if pages_by_original:
                                n_occ = sum(len(v) for v in pages_by_original.values())
                                log(f"  [정오표] 쪽 번호 확인 {len(pages_by_original)}건 "
                                    f"· 본문 {n_occ}항목")
                    except Exception as exc:
                        log(f"  [정오표] 쪽 번호 확인 스킵: {exc}")

                if apply_targets:
                    def progress_cb(current, total):
                        if total > 0:
                            pct = 15 + int((current / total) * 65)
                            self.progress.emit(min(pct, 80),
                                               f"교정 적용 중… {current}/{total}")

                    stats, detail = editor.apply_corrections(
                        correction_objs, progress_cb=progress_cb, stop_event=self._stop)
                    style_marked_cnt = getattr(editor, "last_style_marked", 0)

                    # 취소 — 저장하지 않고 종료(원본 무변경). finally가 HWP를 닫는다.
                    if self._stop.is_set():
                        log("  ⚠ 적용 취소 — 교정본을 저장하지 않았습니다 (원본 파일 무변경).")
                        self.error.emit("사용자에 의해 취소되었습니다.\n"
                                        "교정본은 저장되지 않았고 원본 파일은 변경되지 않았습니다.")
                        return

                    ok_count = (stats.get("dict", 0) + stats.get("ai_typo", 0)
                                + stats.get("ai_polish", 0))
                    occ_count = sum(d.get("replaced", 0) for d in detail if d.get("applied"))
                    log(f"  적용 결과: 적용 {ok_count}건 · 본문 {occ_count}항목 치환 "
                        f"· 실패 {stats.get('fail', 0)}건")

                    if mode == "hwp_memo":
                        # ★결합 모드 — 치환한 자리에 그대로 메모까지 단다. 저장은
                        #   메모 단계가 한 번만 한다(중간 저장본을 남기지 않는다).
                        replaced_by = {d.get("original", ""): int(d.get("replaced", 0))
                                       for d in detail if d.get("applied")}
                        # ★치환한 자리의 **최종 좌표**(`HwpEditor._resolve_spots`) — 메모
                        #   단계가 찾기 없이 그 자리로 곧장 간다. 빨강·형광펜 어느 쪽으로
                        #   표시했든 같고, 누가 고친 자리인지도 정확하다.
                        spots_by = {d.get("original", ""): d.get("spots")
                                    for d in detail if d.get("applied") and d.get("spots")}
                        # 형광펜 자리의 문단 좌표 — 좌표를 확인하지 못한 항목이 빨간 글자
                        #   찾기로 되돌아갈 때만 쓰인다(빨강 필터가 형광펜을 못 읽는다).
                        pen_paras_by = {d.get("original", ""): (d.get("pen_paras") or [])
                                        for d in detail if d.get("applied")}
                        _, detail2, out_hwp = self._run_memo(
                            editor, annot_targets, log, pages_by_original,
                            anchor_corrected=True, replaced_by=replaced_by,
                            pen_paras_by=pen_paras_by, spots_by=spots_by,
                            out_path=self._hwp_out_path("_교정본(메모)"))
                        memo_detail = detail2
                        if self._stop.is_set():
                            return
                    else:
                        # 교정본 저장
                        out_hwp = self._hwp_out_path("_교정본")
                        log(f"  저장 중: {os.path.basename(out_hwp)}")
                        editor.save_as(out_hwp)
                        log("  ✓ 저장 완료")
                        self.progress.emit(85, "교정본 저장 완료")

                elif (mode == "hwp_memo" and self.source_is_corrected
                        and annot_targets and not self._stop.is_set()):
                    # ★'교정본에 메모 추가' — 입력이 이미 교정본이라 치환은 없다.
                    #   앵커는 교정문이고, 우리가 고친 자리는 빨갛게 칠해져 있으므로
                    #   그 색으로 자리를 가린다(브리지 `_match_is_red`).
                    #   그 교정본을 만든 실행이 넘겨준 자리 좌표가 있으면(`base_spots`) 빨간
                    #   글자를 다시 찾지 않고 곧장 간다 — 저장본이라 좌표가 그대로다.
                    stats, memo_detail, out_hwp = self._run_memo(
                        editor, annot_targets, log, pages_by_original,
                        anchor_corrected=True,
                        spots_by=self.options.get("base_spots") or {},
                        out_path=self._hwp_out_path("_교정본(메모)"))
                    detail = memo_detail
                    if self._stop.is_set():
                        return

                elif mode == "memo" and annot_targets and not self._stop.is_set():
                    stats, detail, out_hwp = self._run_memo(
                        editor, annot_targets, log, pages_by_original)
                    if self._stop.is_set():
                        return

                elif mode == "pdf" and self.source_pdf:
                    pass        # PDF 원고 — 변환할 것이 없다. 주석은 아래에서 원고 위에 바로 단다.

                elif mode == "pdf" and not self._stop.is_set():
                    out_pdf = self._run_pdf_export(editor, log)

                elif self._stop.is_set():
                    pass        # 취소 — 아래 공통 관문이 끝낸다('수정하지 않습니다' 안내도 생략)

                else:
                    # 치환은 없다. 문서를 연 것은 쪽 번호를 읽기 위해서일 뿐이다.
                    log(self._no_apply_log(mode, real_corrections, flag_accepted))
                    self.progress.emit(85, "정오표 정리 중…")
            finally:
                if editor is not None:
                    try:
                        editor.close()
                    except Exception:
                        pass
        else:
            # 적용할 치환도, 쪽 번호를 찾을 원문도 없다 — HWP를 아예 열지 않는다.
            log(self._no_apply_log(mode, real_corrections, flag_accepted))
            self.progress.emit(85, "정오표 정리 중…")

        # ── PDF 주석 — 한/글을 닫은 **뒤에** 판다 ────────────────────────────
        #   PDF 파일이 완전히 닫힌 상태에서 열어야 하고, 이 단계는 순수 파이썬이라
        #   COM 세션을 붙들고 있을 이유가 없다.
        if mode == "pdf" and self.source_pdf and not self._stop.is_set():
            pdf_report = self._run_pdf_source_annotate(annot_targets, log)
            out_pdf = pdf_report.get("pdf") or ""
        elif mode == "pdf" and out_pdf and not self._stop.is_set():
            pdf_report = self._run_pdf_annotate(out_pdf, annot_targets, log,
                                                pages_by_original)

        # ★취소 공통 관문 — 여기까지 왔는데 취소됐다면 **결과물을 내지 않는다.**
        #   ⚠ 예전엔 치환·메모 단계 안에서만 취소를 확인했다. 그래서 쪽 번호 확인 중에
        #     취소하면 메모·PDF 분기를 건너뛴 채 아래로 내려와 정오표를 만들고 finished를
        #     보냈다 — 사용자는 취소를 눌렀는데 '메모본 생성 완료 · 메모 0곳'이 떴다
        #     (2026-10-16 감사 실측). PDF는 변환만 끝난 **주석 없는 `_주석.pdf`**가 남았다.
        #   ⚠ 한글 산출물을 **이미 저장했다면**(`out_hwp`) 늦게 눌린 취소는 무시하고 끝까지
        #     간다 — 파일은 디스크에 있는데 '만들지 않았다'고 알리면 그게 거짓말이다.
        if self._stop.is_set() and not out_hwp:
            if out_pdf:
                try:
                    os.remove(out_pdf)      # 이번 실행이 방금 만든 주석 없는 변환본
                except OSError:
                    pass
            log("  ⚠ 취소 — 결과물을 만들지 않았습니다 (원본 파일 무변경).")
            self.error.emit("사용자에 의해 취소되었습니다.\n"
                            "결과물은 만들지 않았고 원본 파일은 변경되지 않았습니다.")
            return

        # 정오표 머리말에 적을 교정 범위 — 윤문 옵션이 켜져있으면 polish, 아니면 typo.
        #   ⚠ 이름이 `mode`였는데 결과물 축(`mode`)과 겹쳐 조용히 덮어쓰고 있었다.
        #     둘은 완전히 다른 축이므로 이름을 갈라 둔다.
        errata_mode = "polish" if self.options.get("scope_polish") else "typo"
        # ⚠ 정오표 생성은 S3(포함 처리)/S4(부분 반영) 재분류 **이후**에 수행한다 —
        #   실제 적용 결과(applied/error/consumed/partial)를 정오표에 반영하기 위함.

        # ⚠ S3·S4는 **치환한 모드에서만** 의미가 있다. 메모·PDF는 글자를 바꾸지 않아
        #   '긴 교정에 먹힘'도 '부분 반영'도 성립하지 않는다 — 그 판정을 돌리면 메모를
        #   못 단 자리(머리말 등)가 '부분 반영 실패'로 둔갑해 거짓 경고가 된다.
        consumed_cnt, partial_cnt, partial_samples = (
            self._reclassify(detail, real_corrections, log)
            if mode in self.MODIFY_MODES and not self.source_is_corrected
            else (0, 0, []))

        # 정오표 데이터 — 검수 패널의 '등장별 결정'과 브리지의 '등장별 실제 적용 결과'를
        #   병합한다. 과거엔 수락 여부만으로 applied를 채워, 문서 반영에 실패한 항목도
        #   '✔ 적용'으로, 사용자가 거절한 항목은 '✖ 실패'로 잘못 기록됐다(정합성 버그).
        #   gen_errata가 꺼져 있어도 만들어 결과에 동봉한다 — 완료 화면의 '정오표 생성'
        #   수동 버튼이 같은 데이터로 진실된 정오표를 만들 수 있게(main_window가 사용).
        base_rows = self.options.get("base_errata_rows")
        if mode == "hwp_memo" and self.source_is_corrected and base_rows:
            # ★'교정본에 메모 추가' — 치환 결과는 **그 교정본을 만든 실행**의 정오표가 정본이다.
            #   여기 detail은 메모 결과뿐이라 그것으로 행을 만들면 메모 순번(빨간 자리 순)이
            #   패널 등장 번호로 읽혀, 부분 거절이 있으면 엉뚱한 행이 '실패'가 된다.
            errata_rows = [dict(r) for r in base_rows]
            self._overlay_memo_notes(errata_rows, detail)
        else:
            errata_rows = self._build_errata_rows(
                detail, pages_by_original,
                pdf_pages=(pdf_report or {}).get("pages_by_original") or {},
                pdf_marked=(pdf_report or {}).get("marked_occ") or {})
            if mode == "hwp_memo" and memo_detail:
                self._overlay_memo_notes(errata_rows, memo_detail)

        errata_path = None
        if self.options.get("gen_errata", True) and errata_rows:
            try:
                self.progress.emit(90, "정오표 생성 중…")
                from output.errata_generator import generate_errata
                errata_path = generate_errata(
                    rows     = errata_rows,
                    hwp_path = self.file_path,
                    # ⚠ 추가 산출물 실행은 **기존 정오표를 덮어쓰지 않는다** — 호출부가
                    #   모드 이름을 붙인 경로를 지정한다(main_window._extra_errata_path).
                    #   None이면 종전대로 `{원본}_정오표.xlsx`.
                    output_path = self.options.get("errata_output_path") or None,
                    options  = {
                        "used_ai":         self.options.get("use_ai", True),
                        "mode":            errata_mode,
                        # 사전 재검증·가드는 항상 동작 → 정오표에도 항상 표기
                        "used_dict":       True,
                        "deep_screening":  self.options.get("deep_screening", False),
                        "output_mode":     mode,
                        # PDF 원고면 '쪽'이 곧 PDF 쪽이다(별도 'PDF 쪽' 칸이 없다).
                        "source_kind":     "pdf" if self.source_pdf else "hwp",
                    },
                )
            except Exception as exc:
                # I5: 무음 실패 방지 — 오류를 사용자에게 알림(교정 적용 자체는 완료됨)
                self.warning.emit(f"정오표 생성 실패 (교정은 적용됨): {exc}")

        self.progress.emit(100, "완료")

        ok_cnt = stats.get("dict", 0) + stats.get("ai_typo", 0) + stats.get("ai_polish", 0)
        # 부분 반영도 실패로 집계 — '적용 성공' 뒤에 숨은 누락을 반드시 드러낸다(S4).
        fail_cnt = max(0, stats.get("fail", 0) - consumed_cnt) + partial_cnt
        if consumed_cnt:
            log(f"  → 실패 {stats.get('fail', 0)}건 중 {consumed_cnt}건은 이미 반영된 "
                f"중복(정상)으로 제외 → 실제 실패 {fail_cnt}건"
                + (f" (반영 수 불일치 {partial_cnt}건 포함)" if partial_cnt else ""))

        # 진단: (진짜) 실패 사유 샘플 + 부분 반영 항목
        fail_samples = []
        for d in detail:
            if d.get("applied") or d.get("consumed"):
                continue
            fail_samples.append({
                "original":  (d.get("original")  or "")[:60],
                "corrected": (d.get("corrected") or "")[:60],
                "error":     d.get("error", ""),
            })
            if len(fail_samples) >= 5:
                break
        fail_samples.extend(partial_samples)

        # ── 모드별 산출 수치 ────────────────────────────────────────────────
        #   ⚠ `applied`는 **한/글 본문 글자를 실제로 바꾼 건수**라는 뜻을 넓히지 않는다.
        #     완료 화면이 그 값으로 '적용 N건'을 그리므로, 메모·주석 수를 여기 담으면
        #     고치지도 않은 문서를 고쳤다고 보고하게 된다. 각자 자기 칸에 싣는다.
        #   ⚠ 결합 모드('교정본+메모')는 메모 결과가 `memo_detail`에 따로 있다 —
        #     `detail`은 치환 결과라 `applied`/`occurrences`가 그걸 쓴다.
        _memo_src = (memo_detail if mode == "hwp_memo"
                     else detail if mode == "memo" else [])
        n_memo     = sum(d.get("memoed", 0) for d in _memo_src)
        n_blocked  = sum(d.get("blocked", 0) for d in _memo_src)
        n_annot    = int((pdf_report or {}).get("annotated") or 0)
        # ★수락했는데 **표시하지 못한 자리** — 교정본의 '부분 반영'에 해당하는 수치다.
        #   메모 불가(머리말)·PDF 미탐·문서에서 못 찾은 등장을 한 숫자로 모은다.
        #   이게 없으면 세 산출물의 표시 자리 수 차이가 화면 어디에도 안 나온다.
        #   ⚠ 결합 모드도 센다 — 치환은 됐어도 메모를 못 단 자리는 '표시 못 함'이다.
        n_unmarked = (sum(1 for r in errata_rows if r.get("unmarked"))
                      if mode in ("memo", "pdf", "hwp_memo") else 0)
        if n_unmarked:
            # ⚠ 결합 모드는 정오표를 끌 수 있다 — 그때 '정오표에 사유 기록'은 거짓말이다.
            log(f"  [{'PDF' if mode == 'pdf' else '메모'}] 표시하지 못한 자리 "
                f"{n_unmarked}곳 · "
                + ("정오표에 사유 기록" if errata_path else "정오표를 끈 실행이라 사유 미기록"))

        self.finished.emit({
            "applied":      ok_cnt if mode in self.MODIFY_MODES else 0,
            # ⚠ 추가 실행('교정본에 메모 추가')은 **치환을 하지 않았다** — detail이
            #   메모 결과라 그대로 세면 고치지도 않은 자리를 고쳤다고 보고하게 된다.
            "occurrences":  (sum(d.get("replaced", 0) for d in detail if d.get("applied"))
                             if mode in self.MODIFY_MODES and not self.source_is_corrected
                             else 0),
            "failed":       fail_cnt,
            "consumed":     consumed_cnt,
            "partial":      partial_cnt,
            "flagged":      len(flag_accepted),   # 기록된 검수(치환 없음) 항목 수
            # ── 한글 미반영 결과물 전용 수치 ─────────────────────────────
            "output_mode":  mode,
            "source_kind":  "pdf" if self.source_pdf else "hwp",
            "errata_only":  errata_only,          # 파생값(하위 호환)
            "to_apply":     len(real_corrections) if errata_only else 0,   # 항목(건)
            "to_apply_occ": (sum(1 for r in errata_rows if r["outcome"] == "todo")
                             if errata_only else 0),                        # 등장(곳)
            # ★원고의 글자 스타일을 지키려고 빨강 글자 대신 **형광펜**으로 표시한 자리(곳).
            #   표시를 못 한 게 아니라 표시 **방식**이 다른 것이므로 `unmarked`와 섞지 않는다.
            "style_marked": style_marked_cnt,
            "memoed":       n_memo,               # 메모를 단 자리(곳)
            "memo_blocked": n_blocked,            # 머리말 등 메모 불가 자리(곳)
            "annotated":    n_annot,              # PDF 주석을 단 자리(곳)
            "unmarked":     n_unmarked,           # 수락했으나 표시 못 한 자리(곳)
            "pdf_path":     out_pdf,
            "pdf_missing":  len((pdf_report or {}).get("missing") or []),
            "hwp_path":     out_hwp,
            "errata_path":  errata_path or "",
            "fail_samples": fail_samples,
            # 완료 화면의 '정오표 생성' 수동 버튼용 — 실제 적용 결과·쪽 번호가 병합된
            #   **등장 단위** 행 데이터(정오표 한 줄 = 이 목록 한 항목).
            "errata_rows": errata_rows,
            # 완료 화면의 '추가 산출물'용 — 이 실행에서 뜬 쪽 번호 스냅숏.
            #   다음 실행에 known_pages로 되돌려 주면 한/글을 다시 뒤지지 않는다.
            "pages_by_original": pages_by_original,
            # 완료 화면의 '교정본에 메모 추가'용 — 이 실행이 치환한 자리의 최종 좌표
            #   (`HwpEditor._resolve_spots`). 저장한 교정본의 좌표 그대로라, 그 위에 메모를
            #   달 때 빨간 글자를 다시 찾지 않고 곧장 간다(`base_spots`).
            "apply_spots": ({d.get("original", ""): d["spots"] for d in detail
                             if d.get("applied") and d.get("spots")}
                            if mode in self.MODIFY_MODES and not self.source_is_corrected
                            else {}),
        })

    # ══════════════════════════════════════════════════════
    # ▌겹치는 교정의 '자리 단위 합성'
    # ══════════════════════════════════════════════════════
    #
    # ★푸는 문제(사용자 보고 2026-08-10 — "세 산출물의 정합성이 맞지 않는다"):
    #   `Correction`은 '원문 하나 → 교정문 하나'라, 같은 낱말이 **자리마다 다른 결과**를
    #   가질 수 없다. 그런데 교정이 겹치면 실제로 그렇게 된다 — '리플렛'은 보통 자리에선
    #   '리플릿'이지만 '리플렛등'→'리플렛 등' 구간 안에서는 '리플릿 등'의 일부다.
    #   지금까지는 겹침을 **경쟁**(긴 쪽이 이김 = shadowed)으로 우회했고, 그 우회가
    #   산출물마다 다르게 새어 나왔다:
    #     · 교정본  — 겉·속을 차례로 치환해 **합성 결과**를 만든다
    #     · 정오표  — shadowed 행을 버려서 그 합성이 **기록되지 않는다**
    #     · 메모·주석 — 그 자리를 아예 표시하지 않는다
    #   그래서 같은 자리에 대해 넷이 서로 다른 답을 갖게 된다.
    #
    # ★해법: 겹치는 수락 교정을 **자리 하나의 합성 편집**으로 묶고, 네 출력이 전부
    #   그 하나를 소비한다. 겉 교정이 합성 결과로 **한 번에** 치환하고, 속 등장은
    #   '흡수됨'으로 표시해 모든 모드에서 건너뛴다.
    #
    # ⚠ **합성하지 않는 선택지는 오답이다.** 겉만 반영하면 '리플렛등'→'리플렛 등'이 되어
    #   오탈자가 그대로 남는다. 정합성 이전에 결과가 틀린다.
    #
    # ⚠ 범위는 **이미 수락된 교정 구간 안**으로 한정한다(사용자 지정). 그 안이면
    #   `_mark_stem_boundary_skips`가 제외(`excluded`)한 조각도 함께 반영한다 —
    #   편집자가 그 구간을 고치기로 이미 정했기 때문이다. 구간 **밖**의 excluded
    #   (예: '고립예방' ⊂ '고립예방사업')는 그대로 보호된다. 실측(실파일 고독사):
    #   겹치는 자리 14곳 중 6곳이 합성 대상, 나머지 8곳은 겉이 속을 이미 흡수.
    def _compose_spots(self, targets: list) -> tuple:
        """겹치는 수락 교정 중 **검수 화면이 이미 합성한** 겉 교정과, 그 합성에 흡수된 속 등장.

        반환 ({}, {(ci, occ) — 겉 교정에 흡수된 속 등장}). 첫 값(합성 교정문)은 언제나 비어
        있다 — `_corrected_of`가 카드 값을 그대로 쓴다.

        ★여기서 **다시 합성하지 않는다**(2026-10-17). 합성은 검수 화면(`ReviewPanel.
          _compose_overlaps`)이 하고, 그 값이 카드에 보인 값 — 곧 **정본**이다. 예전엔 여기서
          한 번 더 합성했는데 두 가지 사고가 났다(실측 · 감사 20원고 중 한 원고, 3건):
            ① 화면이 이미 합성한 값 위에 **또** 얹었다 — 교정문이 원문을 품는 괄호·따옴표
               보충 카드('…포함'→'…포함)')는 합성 뒤에도 원문이 남아 있어 두 번 들어갔다
               (카드 '…포함))' → 교정본 '…포함))))').
            ② 화면이 합성을 포기한 자리를 **다른 규칙**(가장 넓은 '적용 대상' 구간)으로
               합성해, 카드에 없는 문자열이 문서에 들어갔다.
          그래서 이 함수는 흡수 표시만 한다 — 그 속 등장은 겉 교정이 합성값으로 한 번에
          치환하므로 정오표·메모·주석에서 행·표시를 만들지 않는다.
        """
        rows = self.occ_rows or []
        if not rows or not targets:
            return {}, set()
        ci_of = self._ci_of()
        tgt = {ci_of.get(id(c)) for c in targets}
        tgt.discard(None)
        # 화면이 합성한 겉 교정 — 카드 값이 합성 전 값(`_compose_base`)과 다르다.
        composed_ci = {ci for ci in tgt
                       if self.corrections[ci].get("_compose_base")
                       not in (None, self.corrections[ci].get("corrected", ""))}
        if not composed_ci:
            return {}, set()

        # 참여 등장(수락 교정의, 거절되지 않은, 위치를 아는 등장)과 흡수할 수 있는 겉 등장.
        #   ⚠ 겉 등장은 **실제로 치환되는 자리**(보이는 수락 등장)만 친다. 제외(excluded)·가려진
        #     겉 등장은 그 자리를 바꾸지 않으므로 속 등장을 흡수할 수 없다 — 실측(2026-10-17):
        #     제외된 '과학 연구 지원' 속의, 화면에 보이는 수락 카드 '연구 지원'을 흡수로 쳤더니
        #     교정본에서만 그 자리가 빠졌다.
        parts, outers = [], []
        for r in rows:
            ci = r.get("ci")
            if ci not in tgt or r.get("status") == "rejected":
                continue
            s, e = r.get("pos"), r.get("end")
            if not (isinstance(s, int) and isinstance(e, int) and e > s):
                continue
            parts.append((s, e, ci, r.get("occ", 0)))
            if (ci in composed_ci and r.get("status") == "accepted"
                    and not r.get("excluded") and not r.get("shadowed")):
                outers.append((s, e))
        if not outers:
            return {}, set()
        absorbed = {(ci, k) for s, e, ci, k in parts
                    if any(s2 <= s and e <= e2 and (e2 - s2) > (e - s) for s2, e2 in outers)}
        return {}, absorbed

    def _corrected_of(self, c: dict) -> str:
        """이 교정이 실제로 쓸 교정문 — **카드에 보인 값**(겹침 합성은 검수 화면이 이미 했다)."""
        ci = self._ci_of().get(id(c))
        composed = getattr(self, "_composed", None) or {}
        if ci is not None and ci in composed:
            return composed[ci]
        return c.get("corrected", "")

    def _absorbed_occ(self, ci) -> set:
        """이 교정에서 **겉 교정에 흡수된** 등장 번호(검수 패널 좌표계)."""
        absorbed = getattr(self, "_absorbed", None) or set()
        return {k for (c2, k) in absorbed if c2 == ci}

    # ══════════════════════════════════════════════════════
    # ▌등장 좌표계 보정 (교정본 모드 전용)
    # ══════════════════════════════════════════════════════
    def _ci_of(self) -> dict:
        """교정 dict → `self.corrections` 안의 인덱스. occ_rows가 ci로 말하기 때문.

        ⚠ 한 번만 만들어 재사용한다 — 교정 항목마다 새로 만들면 항목 수의 제곱이 된다.
        """
        cache = getattr(self, "_ci_cache", None)
        if cache is None:
            cache = {id(c): i for i, c in enumerate(self.corrections)}
            self._ci_cache = cache
        return cache

    def _plan_occurrences(self, apply_targets: list) -> dict:
        """교정본 모드의 skip 번호 계획 — 브리지가 **실제로 만날 매치 순서**로 정한다.

        검수 패널이 쓴 추출 텍스트가 있으면 브리지 치환 루프를 재현해 정하고
        (`_plan_by_replay`), 없거나 재현이 깨지면 종전 보정(`_plan_occurrences_legacy`)을 쓴다.
        반환 형식은 둘이 같다: {ci: {"skip": [브리지 번호…], "survivors": [패널 등장 번호|None…]}}.
        """
        if self.full_text and self.occ_rows and apply_targets:
            try:
                return self._plan_by_replay(apply_targets)
            except Exception as exc:        # 재현이 깨져도 적용은 종전대로 간다
                # 화면엔 '[적용 계획] 재현 계획 건너뜀'만(activity_panel 스킵 규칙), 사유는 원문 로그에.
                self.log_message.emit(f"  [적용 계획] 재현 계획 건너뜀: {exc}")
        return self._plan_occurrences_legacy(apply_targets)

    def _plan_by_replay(self, apply_targets: list) -> dict:
        """★브리지 치환 루프를 추출 텍스트에서 그대로 돌려 보고 skip 번호를 정한다.

        ★풀려는 문제(감사 2026-10-16 치명 3 · 2026-10-17 실기 재검증 — 교정본이 검수 화면과
          다른데 정오표·S4·대시보드는 전부 '적용'이라고 말했다):
          브리지는 원문을 **문서 처음부터 순차 찾기**로 치환하고, skip 번호는 그 찾기가 만나는
          매치 순서로 센다. 그런데 앞서 치환한 긴 교정이 문서를 바꿔 놓으면 그 순서가 검수
          패널이 센 등장 순서와 달라진다. 실측으로 확인한 길은 넷이다.
            · **새로 생긴 원문** — '고용복지 정책'→'고용복지정책'이 '복지정책'을 만들고,
              '복지정책'→'복지 정책'이 그것을 다시 띄운다. 번호가 밀려 수락한 자리 4곳은 그대로,
              어절 경계 규칙이 보호한 '고용복지정책' 5곳은 띄어졌다(거절 0건에서도 난다).
            · **숨은 속 카드** — 보이는 카드를 거절(또는 검수 필요)해도 그 안에 가려진 카드가
              그 자리를 바꿨다('출산월'(검수) 속 '월이→다리' → '출산다리').
            · **부분 겹침** — '자립 지원 대상'에 걸친 두 카드 중 화면은 하나만 보여 주는데
              교정본은 둘 다 바꿨다. 화면·정오표·메모·PDF대로 **보이는 카드만** 적용한다
              (사용자 결정 2026-10-17).
            · **대소문자** — 한/글 찾기는 영문 대소문자를 가리지 않는다(실측, `_ASCII_FOLD`).
          실기 E2E(한/글 2010): 같은 결정에서 현행 13·128·5곳 불일치 → 이 계획 0곳, 재현 결과와
          실제 교정본이 8회 모두 한 글자도 다르지 않았다. 감사 20원고 × 2시나리오 시뮬레이션
          불일치 35·423곳 → 0곳.

        규칙: 매치가 ① 앞 교정이 한 글자도 건드리지 않은 원문 그대로이고 ② 그 자리가 검수
          화면에 **보이는 수락 등장**(가려지지 않음 · 제외 아님 · 흡수 아님 —
          `occurrence_skipped`와 같은 판정)이면 치환, 그 밖은 전부 건너뛴다. 그러면 교정본은
          '원문에서 보이는 수락 카드 자리만 그 카드 값으로 바꾼 문서'가 된다.
        ⚠ 안전판 둘 — 재현이 틀리면 종전보다 나빠질 수 있으므로:
          · 한 교정이 의도한 자리를 재현에서 **다 만나지 못하면** 그 교정만 종전 계획으로 간다
            (재현은 그 종전 결정을 그대로 흉내 내 다음 교정의 문서 상태를 맞춘다).
          · 결과가 계획 없는 종전 경로와 같은 교정은 계획에 넣지 않는다 — 대부분의 교정이
            지금까지와 **같은 경로**를 그대로 탄다(20원고 실측 3,560건 중 3,410건).
        ⚠ 브리지의 `_clean`이 바꾸는 원문(앞뒤 공백·불가시 문자)은 패널 위치와 맞대 볼 수
          없어 종전 계획으로 보낸다.
        """
        log = self.log_message.emit
        legacy = self._plan_occurrences_legacy(apply_targets)
        ci_of, by_ci = self._ci_of(), self._by_ci()
        # 브리지와 같은 순서 — hwp_editor.apply_corrections와 브리지 apply가 둘 다 원문 길이
        #   내림차순 **안정 정렬**을 한다(apply_targets 순서가 correction_objs 순서다).
        order = sorted(apply_targets, key=lambda c: len(c.get("original") or ""), reverse=True)
        replay = _BridgeReplay(self.full_text)
        plan = {}
        n_changed = n_skip = n_fallback = 0
        for c in order:
            ci = ci_of.get(id(c))
            if ci is None:
                continue
            o_raw = (c.get("original") or "").replace("\r", "\n")
            o, k = _bridge_text(o_raw), _bridge_text(self._corrected_of(c))
            if not o or not k or o == k:
                continue                        # 브리지도 이 항목을 건너뛴다
            tag = -(ci + 2)
            rows = [r for r in by_ci.get(ci, []) if isinstance(r.get("pos"), int)]
            absorbed = self._absorbed_occ(ci)
            want = {r["pos"] for r in rows
                    if not occurrence_skipped(r) and not r.get("shadowed")
                    and r.get("occ") not in absorbed}
            hidden = {r["pos"] for r in rows if r.get("shadowed") and not r.get("excluded")}
            old_skip = self._skip_from(legacy, c)
            res = None
            if rows and o == o_raw:
                res, state = replay.scan(o, k, lambda _n, at, _w=want: at in _w, tag)
                if {at for _n, at, hit in res if hit} != want:
                    res = None                  # 의도한 자리를 다 만나지 못했다 — 믿지 않는다
            if res is None:
                n_fallback += 1
                sk = set(old_skip)
                _res, state = replay.scan(o, k, lambda n, _at, _s=sk: n not in _s, tag)
                if ci in legacy:
                    plan[ci] = legacy[ci]
                replay.commit(state)
                continue
            replay.commit(state)
            occ_at = {r["pos"]: r.get("occ") for r in rows}
            skip = [n for n, _at, hit in res if not hit]
            surv = [occ_at.get(at) if at is not None else None for _n, at, _hit in res]
            base = sorted(set(c.get("skip_occurrences") or []) | absorbed)
            if skip != base or surv != [r.get("occ") for r in rows]:
                plan[ci] = {"skip": skip, "survivors": surv}
            if skip != old_skip:
                n_changed += 1
            # 앞 교정이 만든 글자이거나 화면에 숨은 자리라서 건너뛴 매치(거절·제외와 별개)
            n_skip += sum(1 for _n, at, hit in res
                          if not hit and (at is None or at in hidden))
        # ⚠ 화면 로그 규약: `[태그]` + `n건`, 개별 예시 금지(activity_panel 참조).
        if n_changed or n_skip:
            log(f"  [적용 계획] 겹침 보정 {n_changed}건 · 건너뛸 자리 {n_skip}곳")
        if n_fallback:
            log(f"  [적용 계획] 위치 재현 실패 {n_fallback}건 · 종전 계획 사용")
        return plan

    def _plan_occurrences_legacy(self, apply_targets: list) -> dict:
        """(종전 보정 — 추출 텍스트가 없을 때의 폴백) 치환하면 **사라지는 등장**을 걷어내고,
        남은 것을 다시 번호 매긴다. ⚠ '새로 생기는' 등장은 보지 못한다(`_plan_by_replay`).

        ★풀려는 문제(실측 2026-08-08 · 사용자 보고 "교정본에만 '해야한다' 미반영"):
          apply는 **긴 원문 우선**으로 치환한다. 그래서 '고려해야한다'가 먼저 바뀌면
          그 안에 있던 '해야한다' 5곳이 문서에서 **사라진다**. 그런데
          `skip_occurrences`는 **치환 전** 좌표계(0..13)의 인덱스라, 남은 9곳(0..8)에
          그대로 들이대면 5·8번이 애먼 자리를 가리켜 **멀쩡한 2곳을 건너뛴다**.
          실측: 현행 치환 [0,1,2,3,4,6,7] → 문서에 '해야한다' 2곳 잔존 /
                보정 후 [0..8] 전부 → 0곳 잔존.

        ⚠ `skip_occurrences`를 그냥 비우면 안 된다 — 그 안에는 성격이 다른 셋이 섞여 있다:
          ① 사용자가 거절한 자리 — 치환 후에도 **그대로 있다**. 계속 건너뛰어야 한다
             (지우면 **거절한 자리가 치환되는** 더 나쁜 사고).
          ② `excluded`(긴 낱말 속 조각) — 그 긴 낱말이 교정 대상이 아니면 그대로 있다.
          ③ 더 긴 **적용 교정**에 먹히는 자리 — 이것만 사라진다.
          셋을 가르는 유일한 근거가 **구간 겹침**이라, 검수 패널이 실어 보내는
          `pos`/`end`로 판정한다.

        ⚠ **메모·PDF에는 적용하지 않는다.** 그 두 모드는 문서 글자를 바꾸지 않으므로
          등장이 사라지지 않는다 — 보정하면 오히려 좌표계가 어긋난다.

        반환: {ci: {"skip": [보정된 인덱스…], "survivors": [원래 등장 번호…]}}
              (occ_rows가 없거나 위치를 모르면 그 교정은 아예 담지 않는다 = 종전 동작)
        """
        rows = self.occ_rows or []
        if not rows or not apply_targets:
            return {}
        ci_of = self._ci_of()
        apply_ci = {ci_of.get(id(c)) for c in apply_targets}
        apply_ci.discard(None)

        by_ci = {}
        for r in rows:
            by_ci.setdefault(r["ci"], []).append(r)
        for v in by_ci.values():
            v.sort(key=lambda r: r.get("occ", 0))

        # 실제로 치환될 구간 — 수락됐고, 자기가 가려진 쪽이 아니며, 위치를 아는 등장.
        #   (가려진 등장은 그 자리를 긴 교정이 대신 치환하므로 스스로 구간을 내지 않는다.)
        winners = []          # (ci, start, end, 그 교정의 corrected)
        for ci in apply_ci:
            wc = self.corrections[ci].get("corrected", "")
            for r in by_ci.get(ci, []):
                if r.get("status") != "accepted" or r.get("excluded") \
                        or r.get("shadowed"):
                    continue
                s, e = r.get("pos"), r.get("end")
                if isinstance(s, int) and isinstance(e, int) and e > s:
                    winners.append((ci, s, e, wc))

        plan = {}
        for ci in apply_ci:
            occs = by_ci.get(ci) or []
            if not occs:
                continue
            orig = self.corrections[ci].get("original", "")
            survivors, vanished = [], 0
            for r in occs:
                s, e = r.get("pos"), r.get("end")
                gone = False
                if isinstance(s, int) and isinstance(e, int):
                    # 다른 교정의 치환 구간이 이 등장을 통째로 품고, **그 치환 결과에는
                    #   이 원문이 남지 않을 때만** 사라진다.
                    #
                    # ★⚠ 예전엔 '품기만 하면 사라진다'로 봤다. 그런데 긴 교정이 원문을
                    #   **그대로 두는** 경우가 있다 — 괄호 보충('고립예방센터)' →
                    #   '(고립예방센터)')처럼 글자를 더하기만 하는 교정이 그렇다. 그러면
                    #   브리지의 RepeatFind는 그 자리를 여전히 찾는데 skip은 하나 줄어든
                    #   좌표계로 만들어져 **번호가 통째로 한 칸씩 밀린다.**
                    #   실측 2026-08-10(실파일 고독사): '고립예방' 10등장 중 수락은
                    #   3·4·7이었는데 교정본은 **2·3·6·9**를 바꿨다 — 수락한 2곳을
                    #   빠뜨리고 등장이 아닌 3곳을 고쳤다. 원래 이 보정이 잡으려던
                    #   '고려해야한다'→'고려해야 한다'는 결과에 '해야한다'가 남지 않으므로
                    #   아래 조건에 그대로 걸린다.
                    gone = any(wci != ci and ws <= s and e <= we
                               and orig not in wc
                               for wci, ws, we, wc in winners)
                if gone:
                    vanished += 1
                    continue
                survivors.append(r)
            if not vanished:
                continue          # 밀림 없음 — 종전 그대로 두는 것이 가장 안전하다
            plan[ci] = {
                # ⚠ 판정식은 검수 패널 `_derive`와 **같은 함수**여야 한다. 예전엔 여기서
                #   `status != "accepted"`만 봐서 `excluded`(등장이 아닌 자리)를 놓쳤고,
                #   보정이 발동한 교정은 그 자리들까지 치환됐다 — 실측 사고 기록은
                #   `core.models.occurrence_skipped` 주석.
                "skip": [j for j, r in enumerate(survivors)
                         if occurrence_skipped(r)],
                "survivors": [r.get("occ", j) for j, r in enumerate(survivors)],
            }
        return plan

    def _by_ci(self) -> dict:
        """ci → 등장 행 목록(등장 순). occ_rows를 한 번만 훑는다."""
        cache = getattr(self, "_by_ci_cache", None)
        if cache is None:
            cache = {}
            for r in (self.occ_rows or []):
                cache.setdefault(r["ci"], []).append(r)
            for v in cache.values():
                v.sort(key=lambda r: r.get("occ", 0))
            self._by_ci_cache = cache
        return cache

    def _annot_skip_for(self, c: dict) -> list:
        """메모·PDF가 건너뛸 등장 — 치환용 skip에 **`shadowed`까지** 더한다.

        ★**한 자리에는 표시 하나.** 겹치는 등장은 더 긴 교정이 대표하고(검수 패널
          `_resolve_overlaps`), 정오표도 그 자리에는 행을 만들지 않는다
          (`_build_errata_rows`가 shadowed 행을 버린다). 그런데 메모·PDF만 표시하면
          **정오표에 없는 자리에 표시가 붙어** 세 산출물이 또 갈린다.

        ⚠ 한/글 메모에는 이유가 하나 더 있다. 앞서 박은 메모의 앵커와 **겹치는** 자리에
          메모를 열면, HWP 2010은 `InsertFieldMemo`를 True로 돌려주고 서브스토리까지
          열어 놓고는 그 안의 `InsertText`에서 RPC_E_SERVERFAULT로 죽는다. 그 자리는
          같은 세션 안에서 **어떤 재시도로도 살아나지 않는다**(실측 2026-08-10: 재열기·
          삭제 후 재시도·뒤쪽 좌표 재시도·대기·문서 끝에서 재시도 전부 실패, 102곳 중
          1곳만 회복). 이등분으로 원인 항목을 특정했다 — '키메세지'(36곳)에 메모를 단
          뒤 '메세지를'을 달면 '키메세지를' 속 등장이 죽는다(같은 항목 집합에서
          '키메세지'만 빼면 12/12 성공).

        ⚠ 치환에는 이 목록을 그대로 쓰지 않는다 — 메모·PDF는 문서를 바꾸지 않아 패널 번호가
          곧 찾기 번호지만, 교정본은 앞 교정이 문서를 바꿔 번호가 달라진다. 교정본에서도 같은
          원칙(숨은 자리는 바꾸지 않는다)을 지키되 **브리지 번호로** 계산하는 것이 재현 계획
          (`_plan_by_replay`)이다(2026-10-17 — 예전엔 '숨은 자리는 짧은 교정이 마저 정규화'를
          바랐으나, 그게 거절한 겉 카드 자리까지 바꿨다).
        """
        base = list(c.get("skip_occurrences") or [])
        ci = self._ci_of().get(id(c))
        occs = self._by_ci().get(ci) if ci is not None else None
        skip = set(base) | self._absorbed_occ(ci)
        if not occs:
            return sorted(skip)
        return sorted({r.get("occ", j) for j, r in enumerate(occs)
                       if occurrence_skipped(r) or r.get("shadowed")} | skip)

    def _skip_for(self, c: dict) -> list:
        """이 교정에 실제로 보낼 skip 인덱스 — 보정본이 있으면 그것, 없으면 원본.

        ⚠ **겉 교정에 흡수된 등장은 언제나 건너뛴다** — 그 자리는 겉 교정이 합성 결과로
          한 번에 치환하므로, 여기서 또 치환하면 같은 자리를 두 번 건드린다
          (`_compose_spots`).
        """
        return self._skip_from(getattr(self, "_occ_plan", None) or {}, c)

    def _skip_from(self, plan: dict, c: dict) -> list:
        """주어진 계획표로 이 교정이 보낼 skip 번호(`_skip_for`의 본체 — 재현 계획의 폴백도 쓴다)."""
        ci = self._ci_of().get(id(c))
        absorbed = self._absorbed_occ(ci)
        if ci is not None and ci in plan:
            # 보정 좌표계로 번역 — survivors[j]가 검수 패널의 등장 번호다(None = 앞 교정이
            #   만든 매치라 패널에 없는 자리).
            surv = plan[ci]["survivors"]
            skip = set(plan[ci]["skip"])
            skip |= {j for j, k in enumerate(surv) if k is not None and k in absorbed}
            return sorted(skip)
        return sorted(set(c.get("skip_occurrences") or []) | absorbed)

    # ══════════════════════════════════════════════════════
    # ▌S3·S4 — 치환 결과 재분류 (교정본 모드 전용)
    # ══════════════════════════════════════════════════════
    def _reclassify(self, detail: list, real_corrections: list, log) -> tuple:
        """실패 항목 재분류(S3) + 부분 반영 감지(S4). 반환 (consumed, partial, samples).

        ⚠ **치환한 모드에서만** 의미가 있다. 메모·PDF는 글자를 바꾸지 않아 '긴 교정에
          먹힘'도 '부분 반영'도 성립하지 않고, 그 판정을 돌리면 메모를 못 단 자리
          (머리말 등)가 '부분 반영 실패'로 둔갑해 거짓 경고가 된다.
        """
        # S3: 실패 항목 중 "이미 반영된 것"을 재분류해 실패 집계에서 제외.
        #   (a) 짧은 원문이 긴 성공 교정에 통째로 포함돼 함께 치환된 경우
        #       (긴 교정이 먼저 적용되면 그 안의 짧은 원문은 변형되어 "본문에 없음"이 됨).
        #   (b) 같은 단어가 이미 성공 교정된 경우(일관성 변형 중복).
        #       어간이 본문 부분문자열을 먼저 바꿔, 남은 조사 변형이 0건 매칭된 케이스다.
        #       판정 기준은 '교정 결과 base(조사 제거)'다. 원문 base는 비문 조사형
        #       (예: '홋가이도현와' — 받침 뒤 '와'는 비문이라 형태소 분석이 조사로 못
        #       가름)에서 어긋날 수 있으나, 교정 결과(목표어)는 항상 문법적이라 같은
        #       단어끼리 안정적으로 묶인다. cb != ob 조건으로 '조사만 바꾼 교정'은 제외.
        from core.consistency_pass import _strip_josa

        applied_originals = [d.get("original", "") for d in detail if d.get("applied")]
        # 성공 교정의 '교정 결과 base' 집합 — 같은 단어가 이미 반영됐는지 판단용
        applied_corrected_bases = set()
        for d in detail:
            if not d.get("applied"):
                continue
            ob, cb = _strip_josa(d.get("original", "")), _strip_josa(d.get("corrected", ""))
            if cb and cb != ob:
                applied_corrected_bases.add(cb)

        consumed_cnt = 0
        for d in detail:
            if d.get("applied"):
                continue
            orig = d.get("original", "")
            corr = d.get("corrected", "")
            # (a) 긴 성공 교정에 포함되어 함께 치환됨
            if orig and any(orig in a and orig != a for a in applied_originals):
                d["error"] = "긴 교정 항목에 포함되어 함께 처리됨 (정상)"
                d["consumed"] = True
                consumed_cnt += 1
                continue
            # (b) 같은 단어가 다른 조사형으로 이미 교정됨
            ob, cb = _strip_josa(orig), _strip_josa(corr)
            if cb and cb != ob and cb in applied_corrected_bases:
                d["error"] = "같은 단어의 다른 조사형으로 함께 교정됨 (정상)"
                d["consumed"] = True
                consumed_cnt += 1
                continue

        # S4: 반영 수 대조 — '수락한 등장 수'와 '실제 치환 수' (치명 오류 안전망).
        #   검수 패널이 계산한 본문 실등장 수(occurrences)에서 skip(부분 거절·제외)을 뺀
        #   기대 치환 수보다 실제 치환(replaced)이 적으면, 수락한 교정 일부가 문서에
        #   반영되지 않은 것이다(보이지 않는 조판 문자·찾기 누락 등). 과거엔 replaced≥1이면
        #   '적용 성공'으로만 집계돼 **조용히 누락**됐다(사용자 보고 2026-07-03 — 신뢰성
        #   치명). 이제 부족분을 실패 항목으로 표출해 편집자가 해당 위치를 확인할 수 있다.
        #   ★**많아도** 실패다(2026-10-17) — 수락하지 않은 자리까지 바뀌었다는 뜻이다(아래).
        # ⚠ 기대 치환 수는 **보정 후 좌표계**로 센다 — 긴 교정에 먹혀 사라진 등장까지
        #   기대치에 넣으면 정상 실행이 '부분 반영'으로 오탐된다(`_plan_occurrences`).
        plan = getattr(self, "_occ_plan", None) or {}
        ci_of = self._ci_of()
        expected_by_key = {}
        for c in real_corrections:
            ci = ci_of.get(id(c))
            if ci is not None and ci in plan:
                occ_n = len(plan[ci]["survivors"])
                skip_n = len(plan[ci]["skip"])
            else:
                occ_n = c.get("occurrences")
                if not isinstance(occ_n, int) or occ_n <= 0:
                    continue
                skip_n = len(c.get("skip_occurrences") or [])
            exp = occ_n - skip_n
            if exp > 0:
                expected_by_key[(c["original"], self._corrected_of(c))] = exp
        partial_samples, partial_cnt, over_cnt = [], 0, 0
        for d in detail:
            if not d.get("applied"):
                continue
            exp = expected_by_key.get((d.get("original", ""), d.get("corrected", "")))
            got = d.get("replaced", 0)
            if exp is None or got == exp:
                continue
            orig = d.get("original", "")
            if got > exp:
                # ★초과 반영(2026-10-17) — 수락한 자리보다 **많이** 바뀌었다. 예전엔 got < exp만
                #   봐서, 앞 교정이 만든 글자까지 바뀐 실행(실기 128곳 불일치)도 '실패 0'으로
                #   나갔다(감사 2026-10-16). 재현 계획(`_plan_by_replay`)이 브리지와 같은 매치를
                #   보는 한 생기지 않는다 — 생겼다면 한/글이 재현과 다른 자리를 찾았다는 뜻이고
                #   어느 자리가 더 바뀌었는지는 모르므로 사람이 확인해야 한다.
                over_cnt += 1
                d["partial"] = True
                d["error"] = (f"⚠ 초과 반영 — 수락 {exp}항목보다 많은 {got}항목이 치환됨 "
                              "(다른 자리가 함께 바뀌었을 수 있음 — 해당 원문 수동 확인 필요)")
                if len(partial_samples) < 10:
                    partial_samples.append({
                        "original":  (d.get("original")  or "")[:60],
                        "corrected": (d.get("corrected") or "")[:60],
                        "error":     d["error"],
                    })
                continue
            # 긴 성공 교정이 이 원문을 포함하면 부족분은 그 교정이 함께 처리한 것(정상)
            if orig and any(orig in a and orig != a for a in applied_originals):
                continue
            partial_cnt += 1
            d["partial"] = True
            d["error"] = (f"⚠ 부분 반영 — 수락 {exp}항목 중 {got}항목만 치환됨 "
                          "(나머지 위치는 본문에서 자동으로 찾지 못함 — 해당 원문 수동 확인 필요)")
            if len(partial_samples) < 10:
                partial_samples.append({
                    "original":  (d.get("original")  or "")[:60],
                    "corrected": (d.get("corrected") or "")[:60],
                    "error":     d["error"],
                })
        if partial_cnt:
            log(f"  ⚠ 부분 반영 {partial_cnt}건 — 수락한 등장 수보다 적게 치환됨 "
                "(실패 항목에 표시, 해당 원문 위치 확인 필요)")
        if over_cnt:
            log(f"  ⚠ 초과 반영 {over_cnt}건 — 수락한 등장 수보다 많이 치환됨 "
                "(실패 항목에 표시, 해당 원문 위치 확인 필요)")

        # 둘 다 '수락한 만큼 정확히 바뀌지 않았다'는 실패로 센다(결과 dict의 partial·failed).
        return consumed_cnt, partial_cnt + over_cnt, partial_samples

    # ══════════════════════════════════════════════════════
    # ▌결과물 모드별 실행
    # ══════════════════════════════════════════════════════
    def _memo_text(self, c: dict) -> str:
        """메모 한 장에 들어갈 본문 — 문구는 `output.annot_text`가 단일 출처다
        (PDF 주석과 **같은 말**이어야 한다)."""
        from output.annot_text import annotation_body
        # ⚠ 겹침 합성 결과가 있으면 그것을 적는다 — 편집자가 읽는 문자열과 교정본이
        #   실제로 만드는 문자열이 달라서는 안 된다(`_compose_spots`).
        return annotation_body(c.get("original", ""), self._corrected_of(c),
                               c.get("category", ""), c.get("reason", ""))

    def _hwp_out_path(self, suffix: str) -> str:
        """산출 한글 파일 경로. 추가 실행이 **교정본을 입력으로** 받은 경우에도 이름이
        `…_교정본_교정본(메모)`으로 겹치지 않도록 원본 기준 경로를 옵션으로 받는다."""
        forced = (self.options or {}).get("hwp_output_path")
        if forced:
            return forced
        base, ext = os.path.splitext(self.file_path)
        return base + suffix + ext

    def _run_memo(self, editor, targets: list, log,
                  pages_by_original: dict = None, *,
                  anchor_corrected: bool = False, replaced_by: dict = None,
                  pen_paras_by: dict = None, spots_by: dict = None,
                  out_path: str = "") -> tuple:
        """메모 모드 — 각 자리에 한/글 메모를 단다.

        ★`anchor_corrected`는 '교정본+메모'(output_mode="hwp_memo") 전용이다. 그 모드는
          **치환이 끝난 문서**에 메모를 달므로 앵커가 원문이 아니라 **교정문**이어야 한다
          — 원문은 이미 문서에 없다. 대신 교정문은 원래부터 그 표기였던 자리에도 있으므로
          **치환 단계가 확인한 자리 좌표**(`spots_by` — `HwpEditor._resolve_spots`)로 곧장
          간다. 좌표가 없는 항목(좌표를 확인하지 못한 치환 · 결과 화면의 '교정본에 메모
          추가')만 **빨간 글자색**으로 우리가 고친 자리를 고른다(브리지 `_match_is_red`).
          `skip_occurrences`도 넘기지 않는다 — 거절·제외는 치환 단계가 이미 반영했고,
          문서에 남은 빨간 자리가 곧 '반영된 자리'다.

        ★`pages_by_original`(치환 전 문서에서 실제로 찾은 등장)을 함께 넘긴다 —
          등장 상한을 그 수로 잡아 교정본·PDF와 **같은 자리 집합**을 돈다
          (`HwpEditor.insert_memos`의 cap — 예전 브리지 memo의 occ_cap 주석과 같은 근거).

        ⚠ hwpx direct 백엔드에는 `insert_memos`가 없다(XML만 만지는 백엔드라 메모
          컨트롤을 만들 수 없다). 조용히 넘어가면 '메모본이라는데 메모가 없는 파일'이
          나오므로 명시적으로 알리고 정오표만 남긴다.
        """
        # ⚠ 예전엔 결합 모드가 메모 전에 문서를 저장·닫기·다시 열기(재색인)했다. 메모가
        #   반쯤 죽던 진짜 원인은 '메모 달린 문서에서의 대량 찾기'였고(브리지 메모 머리말
        #   불변식④), 지금은 자리를 다 찾은 뒤에 메모를 달아 재색인이 필요 없다.
        inserter = getattr(editor, "insert_memos", None)
        if inserter is None:
            log("  [메모] 이 백엔드는 메모를 달 수 없습니다 — 정오표만 생성합니다")
            return {}, [], ""

        # ⚠ `color`를 넘기지 않는다 — 메모 모드는 앵커 글자색도 바꾸지 않는다
        #   (사용자 지정 2026-08-07). 원고는 글자도 서식도 그대로다.
        located = pages_by_original or {}
        replaced_by = replaced_by or {}
        pen_paras_by = pen_paras_by or {}
        spots_by = spots_by or {}
        memo_items = []
        for c in targets:
            orig, corr = c["original"], self._corrected_of(c)
            # 검수 카드(치환 없음)는 글자가 그대로라 앵커도 원문 그대로다 — 빨강도 없다.
            is_flag = (corr == orig)
            if anchor_corrected and not is_flag:
                # 실제로 치환된 자리 수 = 상한. 치환 결과를 모르는 추가 실행에서는
                #   '표시 대상 등장 수'(등장 − 표시용 skip)로 어림한다.
                n = replaced_by.get(orig)
                if n is None and spots_by.get(orig):
                    # 추가 실행인데 교정본을 만든 실행의 자리 좌표가 있다 — 그 수가 곧 치환 수.
                    n = len(spots_by[orig])
                if n is None:
                    # 추가 실행 — 치환 결과가 없으므로 '표시 대상 등장 수'로 어림한다.
                    #   ⚠ 0이면 브리지가 안전 상한(_MEMO_FALLBACK_OCC)까지 훑어 엉뚱한 자리를
                    #     맴돈다. 문서에서 실제로 센 등장 수를 차선으로 쓴다.
                    n = max(0, int(c.get("occurrences") or 0)
                            - len(self._annot_skip_for(c)))
                    if not n:
                        n = len(located.get(orig) or ())
                memo_items.append({
                    "original":  corr,          # ★앵커 = 교정문(문서에 실재하는 문자열)
                    "corrected": corr,
                    "reason":    c.get("reason", ""),
                    "source":    c.get("source", "dict"),
                    "skip_occurrences": [],
                    "memo_text": self._memo_text(c),
                    "occ_total": n,
                    "doc_occ":   n,
                    "red_only":  True,
                    # ★빨강이 아니라 **형광펜**으로 표시한 자리(원고 글자 스타일 보존).
                    #   문단 좌표로만 알아볼 수 있어 그대로 실어 보낸다.
                    "pen_paras": pen_paras_by.get(orig) or [],
                    # ★치환 단계가 확인한 자리 좌표 — 있으면 찾기 없이 이 자리에 단다.
                    #   ⚠ 개수가 치환 수와 다르면 쓰지 않는다(빨간 글자 찾기로 되돌아간다).
                    "spots":     (spots_by.get(orig)
                                  if len(spots_by.get(orig) or ()) == n else None),
                    # 정오표·집계가 원문 기준으로 맞물리도록 원래 문자열을 함께 싣는다.
                    "anchor_of": orig,
                })
                continue
            memo_items.append({
                "original":  orig,
                # ⚠ 겹침이 있으면 **합성 결과**를 적는다 — 교정본이 만들 문자열과 같아야 한다.
                "corrected": corr,
                "reason":    c.get("reason", ""),
                "source":    c.get("source", "dict"),
                # ⚠ 치환용 skip이 아니라 **표시용 skip**이다(겹치는 등장까지 뺀다).
                "skip_occurrences": self._annot_skip_for(c),
                "memo_text": self._memo_text(c),
                "occ_total": int(c.get("occurrences") or 0),
                "doc_occ":   len(located.get(orig) or ()),
            })

        def progress_cb(current, total):
            if total > 0:
                pct = 15 + int((current / total) * 65)
                self.progress.emit(min(pct, 80), f"메모 다는 중… {current}/{total}")

        stats, detail = inserter(memo_items, progress_cb=progress_cb,
                                 stop_event=self._stop)

        if self._stop.is_set():
            log("  ⚠ 취소 — 메모본을 저장하지 않았습니다 (원본 파일 무변경).")
            self.error.emit("사용자에 의해 취소되었습니다.\n"
                            "메모본은 저장되지 않았고 원본 파일은 변경되지 않았습니다.")
            return stats, detail, ""

        n_memo    = sum(d.get("memoed", 0) for d in detail)
        n_blocked = sum(d.get("blocked", 0) for d in detail)
        log(f"  [메모] 메모 {n_memo}곳 · 본문 글자 변경 없음")
        if n_blocked:
            # ⚠ 조용히 사라지면 안 된다. 사유는 두 갈래이고 정오표에 각각 적힌다 —
            #   머리말·꼬리말 스토리는 한/글이 메모를 아예 거부하고, 두 교정이 겹쳐 한
            #   자리를 다투면 뒤의 것이 자리 확인에서 걸러진다(브리지 `memo_place`).
            #   ⚠ 여기서 '정오표에 사유 기록'이라고 하지 않는다 — 결합 모드는 정오표를 끌
            #     수 있다. 기록 여부는 정오표를 만든 뒤 `표시하지 못한 자리` 줄이 말한다.
            log(f"  [메모] 메모를 달지 못한 자리 {n_blocked}곳")

        out_hwp = out_path or self._hwp_out_path("_메모본")
        log(f"  저장 중: {os.path.basename(out_hwp)}")
        editor.save_as(out_hwp)
        log("  ✓ 저장 완료")
        self.progress.emit(85, "메모본 저장 완료")
        return stats, detail, out_hwp

    def _run_pdf_export(self, editor, log) -> str:
        """PDF 모드 1단계 — 원본을 PDF로 뽑는다(한/글 문서 무변경).

        ⚠ hwpx direct 백엔드에는 `export_pdf`가 없다(레이아웃 엔진이 없어 PDF를 만들 수
          없다). 그때는 빈 문자열을 돌려 정오표만 남긴다.
        """
        exporter = getattr(editor, "export_pdf", None)
        if exporter is None:
            log("  [PDF] 이 백엔드는 PDF 변환을 지원하지 않습니다 — 정오표만 생성합니다")
            return ""
        base, _ext = os.path.splitext(self.file_path)
        out_pdf = base + "_주석.pdf"
        self.progress.emit(40, "PDF 변환 중…")
        log("  [PDF] 한/글에서 PDF 변환 중…")
        try:
            path = exporter(out_pdf)
        except Exception as exc:
            log(f"  [PDF] 변환 실패: {exc} — 정오표만 생성합니다")
            self.warning.emit(f"PDF 변환 실패 (정오표는 생성됩니다): {exc}")
            return ""
        try:
            size_mb = os.path.getsize(path) / 1_048_576
            log(f"  [PDF] 변환 완료 {size_mb:.1f} MB")
        except OSError:
            pass
        self.progress.emit(60, "PDF 주석 준비 중…")
        return path

    def _run_pdf_annotate(self, pdf_path: str, targets: list, log,
                          pages_by_original: dict = None) -> dict:
        """PDF 모드 2단계 — 뽑아 둔 PDF 위에만 주석을 얹는다.

        ★`pages_by_original`(치환 전 문서에서 실제로 찾은 등장)을 함께 넘긴다 —
          PDF 매치 수를 무엇과 대조할지의 기준이다. 추출 텍스트로 센 `occ_total`은
          문서 찾기 결과와 다를 수 있고, `skip_occurrences`가 사는 좌표계는
          **문서 찾기 쪽**이다(pdf_annotator._align_occurrences 주석).
        """
        try:
            from output import pdf_annotator
        except Exception as exc:
            log(f"  [PDF] 주석 모듈을 불러오지 못했습니다: {exc}")
            return {}
        if not pdf_annotator.available():
            log("  [PDF] 주석 라이브러리가 없어 주석을 달지 못했습니다 "
                "(PDF 변환본은 그대로 남습니다)")
            self.warning.emit(
                "PDF 주석 라이브러리를 불러오지 못해 주석 없이 변환본만 저장했습니다.\n"
                f"({pdf_annotator.unavailable_reason()})")
            return {}

        located = pages_by_original or {}
        items = [{
            "original":  c["original"],
            # ⚠ 메모와 같은 합성 결과 — 세 산출물이 같은 문자열을 말해야 한다.
            "corrected": self._corrected_of(c),
            "reason":    c.get("reason", ""),
            "category":  c.get("category", ""),
            "occ_total": int(c.get("occurrences") or 0),
            "doc_occ":   len(located.get(c["original"]) or ()),
            # ⚠ 메모와 **같은 표시용 skip** — 세 산출물이 같은 자리를 표시해야 한다.
            "skip_occurrences": self._annot_skip_for(c),
        } for c in targets]

        self.progress.emit(70, "PDF 주석 다는 중…")
        try:
            rep = pdf_annotator.annotate(pdf_path, items, logger=log)
        except Exception as exc:
            log(f"  [PDF] 주석 실패: {exc} (변환본은 그대로 남습니다)")
            self.warning.emit(f"PDF 주석 실패 (변환본은 저장됨): {exc}")
            return {}

        log(f"  [PDF] 주석 {rep.get('annotated', 0)}곳 · 항목 {rep.get('items', 0)}건")
        n_miss = len(rep.get("missing") or [])
        if n_miss:
            # ⚠ 조용한 드롭 금지 — PDF에서 못 찾은 원문은 반드시 드러낸다.
            log(f"  [PDF] PDF에서 찾지 못한 원문 {n_miss}건 — 정오표로 확인 필요")
        n_warn = len(rep.get("warnings") or [])
        if n_warn:
            log(f"  [PDF] 위치 자동 대조 실패 {n_warn}건 — 주석에 경고 표시")
        self.progress.emit(85, "PDF 주석 완료")
        return rep

    def _run_pdf_source_annotate(self, targets: list, log) -> dict:
        """★PDF **원고** — 원고 PDF를 그대로 복제해 그 위에 주석을 단다(원고 무변경).

        검수 화면의 등장 자리(`occ_rows`의 pos/end — 추출 텍스트 구간)를 `core.pdf_source`의
        글자 대응표로 PDF 글자 번호로 바꿔 **찾기 없이** 단다(`pdf_annotator.annotate_spots`).
        그러면 세 산출물 정합의 핵심 난제(같은 자리를 다시 찾기)가 생기지 않는다.

        ⚠ 다시 판독한 글이 검수 화면의 글과 **글자 하나라도 다르면** 위치를 믿지 않는다
          (판독기가 바뀐 뒤 이어서 한 검토 등). 그때는 한/글 PDF와 같은 **검색 방식**
          (`pdf_annotator.annotate`)으로 내려간다 — 자리는 덜 정확해도 원고는 다치지 않는다.
        """
        try:
            from output import pdf_annotator
        except Exception as exc:
            log(f"  [PDF] 주석 모듈을 불러오지 못했습니다: {exc}")
            return {}
        if not pdf_annotator.available():
            log("  [PDF] 주석 라이브러리가 없어 주석을 달지 못했습니다")
            self.warning.emit(
                "PDF 주석 라이브러리를 불러오지 못해 주석 PDF를 만들지 못했습니다.\n"
                f"({pdf_annotator.unavailable_reason()})")
            return {}
        try:
            doc = pdf_source.extract_cached(self.file_path)
        except Exception as exc:
            log(f"  [PDF] 원고를 다시 읽지 못했습니다: {exc}")
            self.warning.emit(f"PDF 원고를 다시 읽지 못해 주석을 달지 못했습니다: {exc}")
            return {}

        base, _ext = os.path.splitext(self.file_path)
        out_pdf = base + "_주석.pdf"
        pages = doc.pages_by_original([c["original"] for c in targets])
        self.progress.emit(70, "PDF 주석 다는 중…")

        if self.full_text and doc.text != self.full_text:
            log("  [PDF] 원고 판독 결과가 검토 때와 달라 위치 대신 검색으로 주석을 답니다")
            located = pages
            items = [{
                "original":  c["original"],
                "corrected": self._corrected_of(c),
                "reason":    c.get("reason", ""),
                "category":  c.get("category", ""),
                "occ_total": int(c.get("occurrences") or 0),
                "doc_occ":   len(located.get(c["original"]) or ()),
                "skip_occurrences": self._annot_skip_for(c),
            } for c in targets]
            try:
                rep = pdf_annotator.annotate(self.file_path, items, out_path=out_pdf,
                                             logger=log)
            except Exception as exc:
                log(f"  [PDF] 주석 실패: {exc}")
                self.warning.emit(f"PDF 주석 실패: {exc}")
                return {}
            log(f"  [PDF] 주석 {rep.get('annotated', 0)}곳 · 항목 {rep.get('items', 0)}건")
            return rep

        spots = []
        no_pos = 0
        for c in targets:
            orig = c["original"]
            body = self._memo_text(c)
            skip = set(self._annot_skip_for(c))
            ci = self._ci_of().get(id(c))
            occs = self._by_ci().get(ci) if ci is not None else None
            if occs:
                for j, r in enumerate(occs):
                    k = r.get("occ", j)
                    if k in skip or r.get("excluded") or r.get("shadowed"):
                        continue
                    pos, end = r.get("pos"), r.get("end")
                    if pos is None or end is None or end <= pos:
                        no_pos += 1
                        continue
                    spots.append({"original": orig, "k": k, "body": body,
                                  "ranges": doc.char_ranges(pos, end)})
            else:
                # 검수 패널이 등장을 만들지 않은 교정(전자동) — 문서 등장 순 그대로.
                for k, pos in enumerate(doc.find_all(orig)):
                    if k in skip:
                        continue
                    spots.append({"original": orig, "k": k, "body": body,
                                  "ranges": doc.char_ranges(pos, pos + len(orig))})
        try:
            rep = pdf_annotator.annotate_spots(self.file_path, spots, out_pdf, logger=log)
        except Exception as exc:
            log(f"  [PDF] 주석 실패: {exc}")
            self.warning.emit(f"PDF 주석 실패: {exc}")
            return {}
        rep["pages_by_original"] = pages
        log(f"  [PDF] 주석 {rep.get('annotated', 0)}곳 · 항목 {rep.get('items', 0)}건 "
            "· 원고 글자 위치로 표시")
        if no_pos:
            log(f"  [PDF] 위치를 모르는 자리 {no_pos}곳 — 정오표로 확인 필요")
        self.progress.emit(85, "PDF 주석 완료")
        return rep

    @staticmethod
    def _no_apply_log(mode: str, real_corrections: list, flag_accepted: list) -> str:
        """치환 없이 끝나는 경우의 화면 로그 — **사유가 다르므로 문구도 다르다**.

        ⚠ 화면 로그 규약: `[태그]` + `n건`, 개별 예시 금지(activity_panel 참조).
        """
        tag = {"errata": "정오표만", "memo": "메모", "pdf": "PDF 주석",
               "hwp_memo": "교정본+메모"}.get(mode, "정오표만")
        if mode not in ApplyWorker.MODIFY_MODES:
            return (f"  [{tag}] 원본 파일을 수정하지 않습니다 "
                    f"· 반영 필요 {len(real_corrections)}건 · 검수 {len(flag_accepted)}건")
        return (f"  [{tag}] 적용할 교정이 없습니다 "
                f"· 검수 {len(flag_accepted)}건 기록")

    # ══════════════════════════════════════════════════════
    # ▌정오표 행(= 등장 1곳) 구성
    # ══════════════════════════════════════════════════════
    @staticmethod
    def _memo_miss_note(e) -> str:
        """메모 단계의 등장 기록 하나 → 표시 실패 사유("" = 메모를 달았다)."""
        if e is None:
            return "이 등장을 문서에서 찾지 못해 메모를 달지 못했습니다 (수동 확인 필요)"
        if e.get("blocked"):
            return e.get("note") or "이 자리에는 메모를 달 수 없습니다"
        if not e.get("ok"):
            return "이 자리에 메모를 달지 못했습니다 (수동 확인 필요)"
        return ""

    def _overlay_memo_notes(self, rows: list, memo_detail: list) -> None:
        """결합 모드('교정본+메모') — 치환 결과로 만든 정오표 행에 **메모 결과**를 겹친다.

        ★왜 필요한가(2026-10-16 감사 · 05.hwp 실측): 결합 모드의 정오표는 치환 detail로만
          만들어져, 메모 68곳 중 9곳이 실패해도(`RPC_E_SERVERFAULT`·못 찾음) **사유가 한
          줄도 없었다.** 로그는 '정오표에 사유 기록'이라고 안내했고 결과 화면에도 누락이
          보이지 않았다 — 메모 전용 모드에만 있던 통로가 결합 모드엔 없었던 것이다.

        ★자리 맞추기: 메모 단계는 앵커가 **교정문**이고 빨강(또는 형광펜)으로 우리가 고친
          자리만 골라 문서 순으로 센다(브리지 `memo`의 `visited`). 그 k번째 자리는 치환
          단계가 실제로 바꾼 자리 중 문서 순 k번째다 — `_build_errata_rows`가 그 순번을
          `red_rank`로 행에 남겨 둔다. 검수 카드(글자 불변)는 원문 앵커라 등장 번호(`occ`)
          그대로다.
        ⚠ 글자는 이미 고쳐졌으므로 `outcome`은 바꾸지 않는다(적용은 적용이다) — 사유만 잇고
          `unmarked`로 표시해 집계에 들어가게 한다.
        """
        by_key = {}
        for d in memo_detail or []:
            by_key.setdefault((d.get("original", ""), d.get("corrected", "")), d)
        for r in rows:
            if r.get("note"):
                continue        # 이미 다른 사유가 있다(긴 교정에 포함 등) — 메모 대상이 아니다
            d = by_key.get((r.get("original", ""), r.get("corrected", "")))
            occ = {e.get("i"): e for e in ((d or {}).get("occ_pages") or [])}
            if r.get("outcome") == "applied" and r.get("red_rank") is not None:
                miss = self._memo_miss_note(occ.get(r["red_rank"]))
                if miss:
                    r["note"] = "교정은 반영됨 · " + miss
                    r["unmarked"] = True
            elif (r.get("outcome") == "review" and r.get("occ_accepted")
                    and r.get("occ") is not None):
                miss = self._memo_miss_note(occ.get(r["occ"]))
                if miss:
                    r["note"] = miss
                    r["unmarked"] = True

    def _build_errata_rows(self, detail: list, pages_by_original: dict,
                           pdf_pages: dict = None, pdf_marked: dict = None) -> list:
        """교정 단위 결과를 **등장 단위 정오표 행**으로 펼친다.

        정오표는 '몇 쪽의 무엇을 무엇으로'가 한 줄이어야 하므로, 반복 등장하는 교정은
        등장 수만큼 행이 된다. 각 행의 판정은 세 출처를 합쳐 만든다:
          · 검수 패널의 등장별 결정(self.occ_rows)     → 수락/거절, 등장 아님(excluded)
          · 브리지 apply의 등장별 실적용(d["occ_pages"]) → 실제로 치환됐는지 + 쪽 번호
          · apply 전에 돈 찾기(pages_by_original)        → 미적용 항목의 쪽 번호

        ⚠ 세 좌표계가 같은 등장 인덱스를 쓴다는 것이 이 함수의 전제다(문서 등장 순 =
          브리지 RepeatFind 순 = skip_occurrences 좌표계 — 이 저장소가 부분 거절에서
          이미 기대고 있는 불변식과 동일하다).

        ⚠ `excluded`(등장이 아닌 부분문자열 자리)와 `shadowed`(더 긴 교정이 대표하는
          자리)는 행으로 만들지 않는다 — 전자는 사용자가 결정한 적 없는 항목이고,
          후자는 그 긴 교정의 행과 같은 자리를 두 번 적는 것이 된다.
        """
        pdf_pages = pdf_pages or {}
        pdf_marked = {k: set(v) for k, v in (pdf_marked or {}).items()}
        mode = self.output_mode

        detail_by_key = {}
        for d in detail:
            detail_by_key.setdefault(
                (d.get("original", ""), d.get("corrected", "")), d)

        by_ci = {}
        for r in (self.occ_rows or self._fallback_occ_rows()):
            by_ci.setdefault(r["ci"], []).append(r)

        occ_plan = getattr(self, "_occ_plan", None) or {}

        rows = []
        for ci, c in enumerate(self.corrections):
            orig      = c.get("original", "")
            # ⚠ 겹침 합성 결과가 있으면 정오표의 '수정 후'도 그것이다 — 교정본·메모·주석과
            #   같은 문자열이어야 한다(`_compose_spots`).
            corr      = self._corrected_of(c)
            flag_only = (c.get("source") == "dict_flag" and corr == orig)
            accepted  = c.get("status") == "accepted"
            d         = detail_by_key.get((orig, corr))
            occ_pages = (d or {}).get("occ_pages") or []
            page_by_i = {e.get("i"): e.get("page") for e in occ_pages}
            replaced_i = {e.get("i") for e in occ_pages if e.get("ok")}
            # 치환한 자리의 문서 순 순번 — 결합 모드 메모가 빨간 자리를 세는 좌표계다
            #   (`_overlay_memo_notes`). 치환 detail일 때만 의미가 있다.
            red_rank_of = ({b: j for j, b in enumerate(sorted(
                               x for x in replaced_i if isinstance(x, int)))}
                           if mode in self.MODIFY_MODES and not self.source_is_corrected
                           else {})
            located   = pages_by_original.get(orig) or []
            err       = (d or {}).get("error", "") or ""
            # ★브리지가 말하는 등장 번호는 **보정 후 좌표계**다(교정본 모드에서 긴 교정에
            #   먹혀 사라진 등장이 빠진 순서). 검수 패널의 번호(k)로 조회하려면 되돌려야
            #   한다 — 안 하면 정오표가 엉뚱한 등장을 '실패'로 적는다.
            #   `pages_by_original`(치환 전 스냅숏)은 패널 좌표계 그대로이므로 k를 쓴다.
            #   ⚠ 재현 계획의 survivors에는 None(앞 교정이 만든 매치 — 패널에 없는 자리)이 섞인다.
            surv = (occ_plan.get(ci) or {}).get("survivors")
            bridge_of = ({k: j for j, k in enumerate(surv) if k is not None}
                         if surv else None)
            unfound_k = set()

            occs = by_ci.get(ci)
            if not occs:
                # 검수 패널이 이 교정의 등장을 만들지 않은 경우. **전자동 모드**가
                #   그렇다 — `_build_occurrences`가 거절 교정과 검수 플래그를 아예
                #   건너뛴다(화면에 카드를 그릴 일이 없으므로). 그래도 정오표에는
                #   등장마다 한 줄이 있어야 하므로 찾기로 확인한 등장 수를 쓴다.
                n = max(1, len(located))
                occs = [{"occ": k, "status": c.get("status", "pending"),
                         "excluded": False, "shadowed": False} for k in range(n)]

            # ★브리지가 찾은 자리 수가 기대와 다르면 **쪽 번호로 다시 맞춘다**.
            #   위치 순서만으로 짝지으면 못 찾은 자리가 아니라 **마지막 자리들**이
            #   실패로 적힌다(아래 `_realign_by_page`의 실측 사고).
            if occ_pages:
                expected_ks = (list(surv) if surv
                               else [r.get("occ", i) for i, r in enumerate(occs)])
                if len(occ_pages) != len(expected_ks):
                    fixed, unfound_k = self._realign_by_page(
                        expected_ks, located, occ_pages)
                    if fixed is not None:
                        bridge_of = fixed

            absorbed_k = self._absorbed_occ(ci)
            for r in occs:
                if r.get("excluded") or r.get("shadowed"):
                    continue
                # ⚠ 겉 교정에 흡수된 등장은 행을 만들지 않는다 — 그 자리는 겉 교정의
                #   행이 **합성 결과**로 이미 말하고 있다(`_compose_spots`). 여기서 또
                #   적으면 한 자리를 두 줄로 적는 셈이 된다.
                if r.get("occ", 0) in absorbed_k:
                    continue
                k = r.get("occ", 0)
                # 브리지 좌표계로의 번역(보정이 없으면 k 그대로). None이면 이 등장은
                #   긴 교정에 먹혀 치환 시점에 존재하지 않았다는 뜻이다.
                bk = bridge_of.get(k) if bridge_of is not None else k
                if k in unfound_k:
                    # 브리지의 '찾기'가 이 자리에 닿지 못했다(자동 글머리표 문단 등).
                    bk = None
                # 쪽은 **치환 전 스냅샷**이 정본이다 — apply 중 기록된 쪽은 치환이
                #   진행되며 밀린 값이라 폴백으로만 쓴다(위 '쪽 번호 수집' 주석).
                #   ⚠ located는 패널 좌표계라 k로 찾고, page_by_i는 브리지 좌표계라 bk로.
                page = located[k] if k < len(located) else None
                if page is None and bk is not None:
                    page = page_by_i.get(bk)

                note = ""
                unmarked = False

                def annot_note() -> str:
                    """메모·PDF 모드에서 이 등장의 표시 실패 사유("" = 표시됨)."""
                    if mode == "memo":
                        e = next((x for x in occ_pages if x.get("i") == k), None)
                        return self._memo_miss_note(e)
                    if mode == "pdf":
                        if orig not in pdf_pages:
                            return "PDF에서 이 원문을 찾지 못해 주석을 달지 못했습니다"
                        if k not in (pdf_marked.get(orig) or ()):
                            return ("PDF에서 이 등장을 찾지 못해 주석을 달지 못했습니다 "
                                    "(수동 확인 필요)")
                    return ""

                if flag_only and accepted:
                    outcome = "review"
                    # ★검수 카드도 메모·주석 대상이다(annot_targets) — 표시를 못 했으면
                    #   똑같이 드러낸다. 예전엔 이 경로가 사유를 아예 보지 않았다.
                    if r.get("status") == "accepted" and mode in ("memo", "pdf"):
                        note = annot_note()
                        unmarked = bool(note)
                elif r.get("status") != "accepted":
                    outcome = "rejected"
                elif self.errata_only:
                    # 수락했지만 문서에는 넣지 않았다 — 실패가 아니라 **사람이 반영할
                    #   지시**다. 이걸 'applied'로 적으면 '이미 고쳐졌다'는 거짓말이 되고
                    #   'failed'로 적으면 도구가 실패한 것처럼 읽힌다. 그래서 별도 값.
                    #   메모·PDF 모드도 같다 — 표시만 했을 뿐 글자는 그대로다.
                    outcome = "todo"
                    # ⚠ 다만 **표시조차 못 한 자리**는 반드시 드러낸다. 메모는 머리말·
                    #   꼬리말 스토리에서 한/글이 거부하고, PDF는 원문을 못 찾을 수 있다.
                    #   조용히 'todo'로만 적으면 편집자는 메모가 달린 줄 알고 지나친다.
                    #
                    # ★교정본에는 S4 '부분 반영' 안전망이 있어 "수락 4곳 중 3곳만
                    #   치환"이 드러난다. 메모·PDF에는 그 판정을 돌리지 않으므로
                    #   (글자를 안 바꾸니 성립하지 않는다) **여기가 유일한 통로**다.
                    #   등장별 실적(memo=occ_pages의 ok / pdf=marked_occ)을 그대로 본다
                    #   — 안 그러면 세 산출물의 표시 자리 수가 말없이 갈린다
                    #   (사용자 보고 2026-08-08: "반영된 항목이 다 다른 것 같다").
                    note = annot_note()
                    unmarked = bool(note)
                elif d is None:
                    outcome, note = "failed", "적용 목록에서 누락됨 (수동 확인 필요)"
                elif k in unfound_k:
                    # ★쪽 대조로 **이 자리**가 찾기에 안 잡혔음이 확인됐다. 예전엔 이 사실이
                    #   마지막 등장들에 엉뚱하게 붙었다(`_realign_by_page`).
                    outcome = "failed"
                    note = ("이 등장을 한/글 '찾기'가 잡지 못해 치환되지 않음 "
                            "(자동 글머리표 문단 등 — 수동 확인 필요)")
                elif bk is None:
                    # 치환 시점에 이 자리는 **더 긴 교정이 이미 바꿔 놓았다**. 실패가
                    #   아니라 정상이며, S3가 항목 단위로 세는 것과 같은 판정이다.
                    outcome = "applied"
                    note = "긴 교정 항목에 포함되어 함께 처리됨 (정상)"
                elif occ_pages:
                    # 브리지가 등장별로 기록을 남겼다 = 가장 정확한 판정.
                    outcome = "applied" if bk in replaced_i else "failed"
                    if outcome == "failed":
                        note = err or ("이 등장을 본문에서 찾지 못해 치환되지 않음 "
                                       "(수동 확인 필요)")
                elif d.get("applied") or d.get("consumed"):
                    # 등장별 근거가 없는 경로(AllReplace 폴백·긴 교정에 포함 처리).
                    outcome = "applied"
                    note = err
                else:
                    outcome, note = "failed", err

                # PDF 물리 쪽 — ⚠ 위 `page`(prnpageno)와 **다른 좌표계**다. 구역마다
                #   쪽 번호를 새로 시작할 수 있어 둘 사이에 고정 오프셋도 없다(실측:
                #   PageCount 17인데 문서 끝 prnpageno 18). 그래서 계산하지 않고
                #   PDF에서 직접 찾은 값을 **별도 칸**에 싣는다.
                plist = pdf_pages.get(orig) or []
                pdf_page = plist[k] if k < len(plist) else None

                rows.append({
                    "page":      page,
                    "pdf_page":  pdf_page,
                    "original":  orig,
                    "corrected": corr,
                    "reason":    c.get("reason", ""),
                    "category":  c.get("category", ""),
                    "source":    c.get("source", "dict"),
                    "color":     c.get("color", 0),
                    "outcome":   outcome,
                    "note":      note,
                    # ── 정오표 칸이 아니라 집계·결합 모드 메모 대조용 ──
                    #   수락했는데 메모·주석으로 표시하지 못한 자리(결과 화면의 '표시 못 함').
                    "unmarked":  unmarked,
                    "occ":       k,
                    "occ_accepted": r.get("status") == "accepted",
                    # 치환한 자리의 문서 순 순번(결합 모드 메모의 좌표 — _overlay_memo_notes).
                    "red_rank":  (red_rank_of.get(bk)
                                  if outcome == "applied" and not note else None),
                })
        return rows

    @staticmethod
    def _realign_by_page(expected_ks: list, located: list, occ_pages: list) -> tuple:
        """★브리지가 찾은 자리 수가 기대와 다를 때 **쪽 번호로** 다시 짝지운다.
        반환 ({패널 등장 k: 브리지 등장 번호}, {찾기가 놓친 k…}) — 실패하면 (None, set()).

        ★풀려는 문제(실측 2026-08-10 · 사용자 보고 "94쪽 리플렛 2개는 치환 성공인데
          정오표엔 실패로 나온다"):
          한/글 '찾기'는 자동 글머리표 문단 등 **닿지 못하는 자리**가 있다(memory:
          find-blindspot-auto-bullet). 그러면 브리지의 등장 목록이 검수 패널보다 짧아지는데,
          예전 코드는 둘을 **순서로만** 짝지었다. 그래서 앞에서 한 칸 밀린 뒤로 전부
          어긋나, 실제로 못 고친 자리(51·69쪽) 대신 **맨 뒤 두 줄(94쪽)**이 실패로 적혔다.
          실측: 원고 '리플렛' 15곳 중 4곳은 긴 교정이 흡수, 남은 11곳 중 9곳만 찾기가
          잡았다 — 교정본에 남은 것은 51·69쪽인데 정오표는 94쪽 2줄을 실패로 적었다.

        쪽 번호는 두 좌표계가 **공유하는 유일한 값**이다. 둘 다 문서 순이므로 순서를
        지키며 훑되, 쪽이 어긋나면 그 패널 등장을 '못 찾음'으로 넘긴다.

        ⚠ 두 겹의 안전장치 — 어설픈 추측으로 엉뚱한 자리를 실패로 적지 않기 위함:
          ① 정렬이 끝났을 때 브리지 항목이 남으면 **포기**한다(정렬이 틀렸다는 뜻).
          ② 못 찾은 수가 개수 차이와 **정확히 같아야** 채택한다. 치환 중 쪽 밀림
             (`occ_pages`의 쪽은 apply 도중 값이다)으로 우연히 맞아떨어진 정렬을 거른다.
          둘 중 하나라도 어긋나면 None을 돌려주고 호출부는 종전의 위치 기반을 쓴다.
        """
        if not occ_pages or not expected_ks:
            return None, set()
        gap = len(expected_ks) - len(occ_pages)
        if gap <= 0:
            return None, set()          # 브리지가 더 많이 찾았다 — 이 방법의 범위 밖

        bridge_of, unfound = {}, set()
        i = 0
        for k in expected_ks:
            # ⚠ k가 None이면 재현 계획이 예상한 '앞 교정이 만든 매치'다 — 패널 자리가 없어 쪽을
            #   모르므로 순서대로 짝짓기만 한다(정오표 행은 생기지 않는다).
            pk = located[k] if isinstance(k, int) and 0 <= k < len(located) else None
            pb = occ_pages[i].get("page") if i < len(occ_pages) else None
            # 쪽을 모르는 쪽이 있으면 순서대로 짝짓는다(최선 추정).
            if i < len(occ_pages) and (pk is None or pb is None or pk == pb):
                if k is not None:
                    bridge_of[k] = occ_pages[i].get("i", i)
                i += 1
            else:
                unfound.add(k)
        if i != len(occ_pages) or len(unfound) != gap:
            return None, set()
        return bridge_of, unfound

    def _fallback_occ_rows(self) -> list:
        """검수 패널의 등장 정보가 없을 때(구버전 호출) 교정 단위로 최소 복원.

        `occurrences`는 shadowed를 세지 않아 실제 등장 수보다 작을 수 있으므로
        `skip_occurrences`의 최댓값으로 보정한다 — 정확하진 않지만, 행이 통째로
        사라지는 것보다 낫다.
        """
        rows = []
        for ci, c in enumerate(self.corrections):
            skip = set(c.get("skip_occurrences") or [])
            n = c.get("occurrences")
            n = n if isinstance(n, int) and n > 0 else 1
            if skip:
                n = max(n, max(skip) + 1)
            acc = c.get("status") == "accepted"
            for k in range(n):
                rows.append({
                    "ci": ci, "occ": k,
                    "status": "accepted" if (acc and k not in skip) else "rejected",
                    "excluded": False, "shadowed": False,
                })
        return rows
