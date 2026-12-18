"""
ui/workers/proofreading_worker.py — 교정 분석 QThread 워커
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
표준국어대사전 1차 스크리닝 → Gemini AI → 사전 재검증 파이프라인을
백그라운드에서 실행. Signal로 UI에 실시간 진행 상황 전달.
"""

import re
import threading
import traceback
import unicodedata

from PySide6.QtCore import QThread, Signal

from core import (
    ConfigLoader,
    Correction,
    CorrectionMerger,
    HwpEditor,
    DOC_WARN_CHARS,
)
from core.models import HL_DICT, HL_TYPO
from core.correction_engine import build_engine
from core import ai_guards
from core import pdf_source
from core import user_dict_file


# AI(생성) 과교정 가드 4종(비한글 잘라내기·괄호 구조·영문 병기·캡션 대량삭제)은
#   core/ai_guards.py로 분리했다(워커·eval 골드셋 공용 — 검증 일관성). 여기선 import해서 쓴다.

# 저자 의도 빈도 임계치 — 비표준 표기를 문서에 이 횟수 이상 반복하면 '의도된 표기'로 보고
#   ⑤ 사전 안전망은 카드를 빼고([6]), 규범표기([5.7]/[5.8])는 자동적용(high) 대신 검수 카드
#   (low)로 강등한다(사용자 결정 2026-06-30). 진짜 오탈자는 보통 1~2회에 그친다.
_FREQ_INTENTIONAL = 3

# 자동 글머리표로 쓰이는 문자들. **문단 속성이지 글자가 아니다** — GetText는 글자처럼
#   내주지만 문서에는 그 글자가 없어 찾기가 닿지 못한다(실측 2026-08-07: '∙비용분석'
#   찾기 불가 / '∙'만 뗀 '비용분석'은 가능). [9.5] 문서 대조에서 미검출 사유를 이름
#   붙이는 데만 쓴다 — ⚠ 이 문자를 떼어 교정을 살리려 하지 말 것. 떼는 순간 '변경'처럼
#   문서 곳곳에 있는 낱말이 되어 엉뚱한 자리에 적용된다.
_BULLET_HEADS = ("∙", "·", "•", "‧", "⋅", "ㆍ", "◦", "○", "▪", "▫", "-", "―")


def _flag_cover(merged: list):
    """사전 안전망([6])·재개방([9.6])이 '이미 다른 교정이 다룬 미등재어'를 판정하는 술어.

    ⚠ [6]과 [9.6]은 **반드시 이 함수 하나**를 쓴다 — 둘이 다르면 [9.6]이 [6]의 판정을 조용히 뒤집는다.
    두 방향을 다르게 본다:
      · 미등재어 ⊆ 교정 원문의 한글 런 — 교정이 그 낱말을 품고 있다(어느 카드든).
      · 교정 원문 ⊆ 미등재어 — '케릭터'를 고친 카드가 '케릭터를'을 덮는 경우. 이 방향은 원문이
        **한글 런 하나**인 카드의 2음절 이상 런만 센다. 예전엔 다어절 카드('수요 를'·'가 본')의
        1글자 런('를'·'로'·'대')이 거의 모든 미등재어에 들어 있어 진짜 오타('캐릴터를')까지
        덮었다(2026-10-19 코퍼스: AI 끈 20원고의 억제 51건 중 46건).
    윤문(ai_polish)은 원문이 문장 전체라 한 문장의 모든 어휘를 덮으므로 제외한다.
    반환: clean → bool 판정 함수.
    """
    runs, whole = set(), set()
    for c in merged:
        if c.source == "ai_polish":
            continue
        rs = re.findall(r"[가-힣]+", c.original)
        runs.update(rs)
        if len(rs) == 1 and len(rs[0]) >= 2:
            whole.add(rs[0])

    def covered(clean: str) -> bool:
        return (any(clean in r for r in runs)
                or any(w in clean for w in whole))
    return covered


def _drop_flags_under_consistency(merged: list) -> int:
    """같은 원문의 띄어쓰기 일관성 카드(`consistency_flip`)가 있으면 그 사전 안전망 카드(dict_flag)를
    뺀다 — 낱말은 이미 카드로 보이고, 같은 원문 카드 두 장은 적용 등장 인덱스를 어긋나게 한다. 뺀 수 반환.

    ⚠ 일관성 카드를 만드는 단계가 **둘**이라([7] 2분할 finder · [9.2] 이음매 미탐 보완) 둘 다 끝난
      **[9.2] 뒤 한 곳**에서 부른다. 예전엔 [7] 안에서만 뺐다 — ① [9.2]가 만든 카드('일자리 수(19) :
      일자리수(1)' — 뒷말이 1글자라 2분할 finder 밖)에는 규칙이 닿지 않아 같은 원문 카드가 두 장 남았고
      ② [7] 카드가 [9.2]에서 방향 오판으로 제거되면 그 낱말은 안전망 카드까지 잃었다(2026-10-19
      코퍼스 계층 간 불변식 검사 `unique_original`이 찾음).
    """
    cons = {c.original for c in merged if c.consistency_flip}
    if not cons:
        return 0
    n0 = len(merged)
    merged[:] = [c for c in merged if not (c.source == "dict_flag" and c.original in cons)]
    return n0 - len(merged)


class ProofreadingWorker(QThread):
    """교정 분석 백그라운드 워커"""

    # ── 시그널 ─────────────────────────────────────
    progress    = Signal(int, str)    # (퍼센트, 메시지)
    log_message = Signal(str)         # 로그 라인
    step_changed = Signal(str, str)   # (단계ID, 메시지)
    finished    = Signal(list)        # 교정 결과 리스트(dict)
    error       = Signal(str)         # 에러 메시지
    text_extracted = Signal(str)      # 추출된 원문 텍스트
    page_count_extracted = Signal(object)  # 문서 총 페이지 수(int) 또는 None
    # ⚠ 추출 단계의 두 목록은 **범위가 다르다. 서로 대체하지 말 것.**
    #   note_lines     = 컨트롤 텍스트 **전부**(각주·미주·글상자·표·목차·머리말).
    #                    AI 앞덧붙임 가드 ⑱만 쓴다(워커 내부) — 넓을수록 보호가 두텁다.
    #   footnote_lines = 그중 **실제 각주·미주**만(`fn`/`en` ctrl로 확정). 미리보기
    #                    `[각주]` 표지 전용(이 시그널) — note_lines로 그리면 조판부호가
    #                    붙은 모든 항목에 표지가 달린다(사용자 보고 2026-07-30, 실측 1,719 vs 3).
    footnote_lines_extracted = Signal(list)

    def __init__(self, file_path: str, options: dict, parent=None):
        super().__init__(parent)
        self.file_path = file_path
        self.options   = options
        self._stop     = threading.Event()
        self._pct      = 0        # 마지막으로 내보낸 퍼센트(역행 방지)
        self._pct_msg  = None     # 마지막으로 내보낸 문구(같은 값 반복 방출 차단)

    def request_stop(self):
        self._stop.set()

    # ── 진행률 ────────────────────────────────────────
    #  ⚠ 진행률은 **_emit_pct 한 곳으로만** 내보낸다(2026-08-06).
    #    예전엔 self.progress.emit(고정값)을 단계마다 흩뿌려, 가장 오래 걸리는 AI 단계가
    #    40%에서 멈춰 있다가 끝나는 순간 80%로 튀었다(사용자 보고). 구간(band)을 정해
    #    그 안에서 실제 진행 비율로 채우는 방식으로 바꿨고, 역행·중복 방출은 여기서 막는다.
    #    ── 구간 배분(합 100) ──
    #      3~8    추출        8~20   사전 스크리닝
    #      20~70  AI 분석(가장 김 — 청크 진행률로 채움)
    #      70~97  병합·일관성·재검증·결정론 패스   97~100  문서 대조 검증·마무리
    def _emit_pct(self, pct: float, msg: str = ""):
        """단조 증가 진행률 방출 — 숫자나 문구가 실제로 바뀔 때만 시그널을 보낸다.

        ⚠ 기어가는 진행률은 초당 여러 번 들어온다(AI 호출 중 0.4초 간격). 같은 값을
          그대로 다시 쏘면 GUI 스레드가 매번 깨어나므로 여기서 걸러 낸다.
        ⚠ 뒤로 가는 값은 **버린다** — 단계마다 기준이 달라 역행이 섞이면 막대가
          되감기는 것처럼 보인다.
        """
        p = int(max(0, min(100, pct)))
        if p <= self._pct and msg == self._pct_msg:
            return
        if p > self._pct:
            self._pct = p
        self._pct_msg = msg
        self.progress.emit(self._pct, msg)

    def _band(self, lo: int, hi: int, frac: float, msg: str = ""):
        """구간 [lo, hi]를 frac(0~1)만큼 채운 값으로 방출."""
        frac = max(0.0, min(1.0, frac))
        self._emit_pct(lo + (hi - lo) * frac, msg)

    def run(self):
        try:
            self._execute()
        except RuntimeError as exc:
            self.error.emit(str(exc))
        except Exception as exc:
            self.error.emit(f"처리 중 오류: {exc}\n{traceback.format_exc()}")

    def _execute(self):
        opts = self.options
        log  = self.log_message.emit

        # [1] 텍스트 추출 — open/close를 try/finally로 보호 (32비트 워커 누수 방지)
        is_pdf = pdf_source.is_pdf(self.file_path)
        self.step_changed.emit("extract", "PDF 텍스트 판독 중…" if is_pdf
                               else "HWP 파일 열기 및 텍스트 추출 중…")
        self._emit_pct(3, "파일 열기 중…")

        editor = HwpEditor(self.file_path, logger=log)
        try:
            editor.open()
            text = editor.get_text()
            page_count = getattr(editor, "last_page_count", None)  # hwpx direct 등은 None
            # 각주·글상자에서 실려 온 **라인 인덱스**. 추출 텍스트는 재배열하지 않고
            #   분류만 받는다(이유는 hwp_bridge_worker._classify_note_lines 주석).
            #   ⚠ 아래 NFC 정규화는 개행을 가감하지 않으므로 라인 인덱스가 유지된다.
            note_lines = getattr(editor, "last_note_lines", None) or []
            footnote_lines = getattr(editor, "last_footnote_lines", None) or []
            # 강제 줄 나눔 복원 — 한/글 텍스트 추출이 버리는 조판부호를 되살린 건수.
            #   0이 아니면 추출 텍스트가(따라서 교정 결과도) 달라지므로 사유를 남긴다.
            _lb = getattr(editor, "last_linebreaks", 0) or 0
            if _lb:
                log(f"  → 강제 줄 나눔 {_lb}곳 복원 (줄이 나뉜 자리에서 어절이 붙어 "
                    f"추출되던 문제 — 없는 낱말 오탐·오교정 방지)")
        finally:
            try:
                editor.close()
            except Exception:
                pass

        # HWP 추출 텍스트를 **NFC로 정규화**한다. 일부 파일은 한글이 NFD(자모 분리:
        #   ㅅ+ㅏ+ㅇ…)/NFC 혼합 형태로 추출돼, `re.sub(r"[^가-힣]", "", w)`가 결합 자모를
        #   떨어뜨려 '상용화'가 깨진 부분열('상' 등)로 축약된다 → 사전에 **거짓 미탐**(사용자
        #   보고 2026-07-01: 등재어 '상용화'가 갑자기 '어느 사전에도 없음'으로 87회 플래그).
        #   사전(stdict)·kiwi·일관성 패스(consistency_pass)는 모두 NFC를 표준 비교형으로
        #   가정하므로 파이프라인 진입점에서 한 번 통일한다(NFC 문서엔 무연산=무회귀).
        text = unicodedata.normalize("NFC", text)

        char_count = len(text.replace("\n", "").replace(" ", ""))
        if page_count:
            log(f"  추출 완료 — {page_count:,}쪽 · {char_count:,} 글자")
        else:
            log(f"  추출 완료 — {char_count:,} 글자")

        if char_count < 10:
            if is_pdf:
                self.error.emit("PDF에서 읽을 수 있는 글자가 거의 없습니다. 스캔(이미지) PDF는 "
                                "교정할 수 없습니다 — 글자를 선택할 수 있는 PDF인지 확인하세요.")
            else:
                self.error.emit("추출된 텍스트가 너무 짧습니다. 파일을 확인하세요.")
            return

        if char_count > DOC_WARN_CHARS:
            log(f"  ℹ 문서가 큽니다 ({char_count:,}자). AI 분석에 수 분 이상 소요될 수 있습니다.")

        self.text_extracted.emit(text)
        self.page_count_extracted.emit(page_count)
        self.footnote_lines_extracted.emit(list(footnote_lines))
        if note_lines:
            log(f"  각주·글상자 등 컨트롤 {len(note_lines)}줄 식별 — 본문 문장을 쪼갠"
                " 자리의 AI 덧붙임 오탐을 차단합니다.")
        if footnote_lines:
            log(f"  그중 실제 각주 {len(footnote_lines)}줄 — 미리보기에 '각주'로 표시합니다.")
        self._emit_pct(8, "텍스트 추출 완료")

        # [1.5] 사용자 첨부 사전 — **모든 교정 로직의 최선행 계층**(사용자 지시 2026-09-03).
        #     엑셀이 첨부되지 않았으면 udict가 None이라 이 기능은 통째로 잠들어 있고
        #     기존 파이프라인이 한 글자도 달라지지 않는다(옵션 부재 = 기존 동작).
        #     첨부됐으면 두 가지가 동시에 켜진다:
        #       ① 사용자가 적은 원문→교정문이 그대로 교정 카드가 된다([4.6]에서 주입).
        #       ② 그 사전에 등재된 낱말은 다른 어떤 계층도 고칠 수 없다(보호막).
        #     ⚠ 여기서 **먼저** 읽는 이유는 ②가 사전 스크리닝([2])보다 앞서야 하기 때문이다.
        #       스크리닝 결과는 AI 프롬프트 컨텍스트로 들어가므로, 보호 낱말이 '미등재어'로
        #       실려 나가면 AI에게 고치라고 권하는 셈이 된다.
        udict = None
        _udict_path = opts.get("user_dict_path") or ""
        if _udict_path:
            udict = user_dict_file.load(_udict_path, logger=log)
            if udict is not None and not udict:
                log("  [사용자 사전] 사용할 수 있는 항목이 없습니다 — 기존 교정 로직만 수행합니다")
                udict = None

        # [2] 사전 인프라 준비 + 1차 원문 스크리닝 (항상 ON — 사전이 기본 베이스)
        #     ▸ 사전은 "항상 켜는 기본 도구"다. 원문을 직접 훑어 미등재어(=비단어)를
        #       탐지하는 1차 스크리닝(①)을 매 실행 수행한다 — AI on/off와 무관.
        #       이 결과는 (a) AI 프롬프트 컨텍스트(KAGEC)와 (b) AI가 놓친 미등재어를
        #       '검수 필요' 카드로 띄우는 사전 안전망([6])에 함께 쓰인다.
        #     ▸ 과거 deep_screening 옵트인(기본 OFF)은 폐지됨 — 사전 탐지가 옵션이라
        #       치명적 미탐(예: '상담채녈')이 났다. 이제 사전이 기본, AI가 선택 레이어다.
        #       (성능 튜닝은 후속 과제 — 정확성 우선)
        suspicious_words = []
        validator = None
        is_likely_typo = lambda _w: True   # nikl_dict 로드 실패 시 폴백(필터 무력화)
        try:
            # 루트 경로의 nikl_dict 모듈 임포트
            import sys
            import os
            sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
            from nikl_dict import (KoreanDictValidator, is_likely_typo,
                                   is_registered_online, is_registered_onterm,
                                   lookup_word)
            validator = KoreanDictValidator()
        except ImportError as e:
            log(f"  [사전] 모듈 로드 실패: {e} — 사전 기능 비활성")
            is_registered_online = lambda _w: False
            is_registered_onterm = lambda _w: False
            lookup_word = lambda _w: {"exists": False}

        if validator is None or not validator.available:
            if validator is not None:
                log("  [사전] data/stdict.db 미존재 — 사전 기능 비활성")
        elif not self._stop.is_set():
            self.step_changed.emit("screening", "표준국어대사전 원문 스크리닝 중…")
            # 파이프라인 단계 경계 마커 — 활동 로그가 '무엇이 언제 시작/끝났는지'를
            #   읽을 수 있게 한다(사용자 요청 2026-07-23). 사전을 못 쓰는 경우엔
            #   찍지 않는다 — 위 분기가 '미존재' 사유를 이미 남긴다.
            log("[사전(국립국어원) 분석 시작]")
            self._emit_pct(10, "사전 스크리닝 중…")
            suspicious_words = validator.extract_suspicious_words(text, stop_event=self._stop)
            self._emit_pct(14, "사전 스크리닝 완료 — 미등재어 확인 중…")
            stats = getattr(validator, "last_stats", {})
            log(
                f"  → 사전 미등재/비표준 어휘 {len(suspicious_words)}개 발견"
                + (f" (전체 유니크 {stats.get('total_unique', '?')}개 중)" if stats else "")
            )
            if suspicious_words and opts.get("use_ai", True):
                log(
                    "    ※ 대부분은 작가 의도 어휘(캐릭터명·외래어·전문용어). "
                    "AI가 진짜 오탈자만 골라 교정하고, AI가 놓친 미등재어는 '검수 필요' 카드로 띄웁니다."
                )

        # [2.5] 사용자 사전 보호 — 등재 용어를 스크리닝 결과에서 **먼저** 뺀다.
        #   suspicious_words는 (a) AI 프롬프트 컨텍스트와 (b) 사전 안전망 카드([6])의
        #   씨앗을 겸한다. 사용자가 "이 표기가 맞다"고 적어 낸 낱말을 '미등재어'로 실어
        #   보내면 AI에게 고치라고 권하는 셈이고, 안전망은 이미 답이 나온 낱말에 '검수
        #   필요' 카드를 띄운다. 둘 다 여기서 한 번에 끊는다.
        #   ⚠ 이건 프롬프트를 바꾸는 게 아니라 **목록에서 빼는** 것이다 — 프롬프트 본문·
        #     순서 변경은 실측으로 금지돼 있다(memory `gemini-call-hardening-and-prompts`).
        if udict is not None and suspicious_words:
            _before = len(suspicious_words)
            suspicious_words = [sw for sw in suspicious_words
                                if not udict.covers(sw.split(" (", 1)[0].strip())]
            _removed = _before - len(suspicious_words)
            if _removed:
                log(f"  [사용자 사전] 등재 용어 {_removed}건을 미등재어 목록에서 제외 "
                    "(AI 컨텍스트·검수 카드에서 함께 빠짐)")

        # 스크리닝 결과를 (어휘, clean, 사유) 구조로 1회 파싱 — 안전망/검수 모드 공용.
        #   suspicious_words 포맷: "어휘 (사유)" (nikl_dict.extract_suspicious_words).
        dict_flags = []
        _seen_flag = set()
        for sw in suspicious_words:
            word = sw.split(" (", 1)[0].strip()
            clean = re.sub(r"[^가-힣]", "", word)
            if len(clean) < 2 or clean in _seen_flag:
                continue
            _seen_flag.add(clean)
            reason = sw.split(" (", 1)[1].rstrip(")").strip() if " (" in sw else "표제어 확인 필요"
            dict_flags.append((word, clean, reason))

        # 우리말샘 API 캐싱 폴백 — 로컬 DB가 놓친 실재어(대행사·돌봄 등)를 라이브
        #   사전으로 확인해 거짓 '검수 필요'를 제거. 호출 최소화를 위해 '오타로 보이는'
        #   후보(is_likely_typo)만 조회하고, 결과는 영구 캐시(api_cache.db)된다.
        #   키 없음/오프라인이면 is_registered_online이 모두 False → 기존 동작.
        try:
            from nikl_api import available as _api_available
            _use_api = _api_available()
        except Exception:
            _use_api = False
        if _use_api and dict_flags and not self._stop.is_set():
            self.step_changed.emit("screening", "우리말샘 사전 API로 미등재어 확인 중…")
            kept_flags, online_hits = [], 0
            # 직렬 네트워크 조회라 건수에 비례해 오래 걸린다 → 구간 14~17을 채우며 진행.
            _n_flags = len(dict_flags)
            for _i, (word, clean, reason) in enumerate(dict_flags):
                if _i % 5 == 0:
                    self._band(14, 17, _i / _n_flags,
                               f"우리말샘 확인 중… {_i}/{_n_flags}")
                if self._stop.is_set():
                    kept_flags.append((word, clean, reason))
                    continue
                if is_likely_typo(word) and is_registered_online(word):
                    online_hits += 1   # 라이브 우리말샘 등재 실재어 → 오타 아님, 제외
                    continue
                kept_flags.append((word, clean, reason))
            if online_hits:
                log(f"  → 우리말샘 API: 로컬 DB 누락 실재어 {online_hits}건 확인·제외 (거짓 검수 방지)")
            # 키 무효·한도 초과 등 API 오류 — 조회는 거기서 멈추고(nikl_api) 결과는 캐시하지
            #   않는다. 사유를 남기지 않으면 온라인 확인이 꺼진 줄 아무도 모른다.
            try:
                from nikl_api import last_error as _api_last_error
                _api_err = _api_last_error()
            except Exception:
                _api_err = ""
            if _api_err:
                log(f"  ⚠ 우리말샘 API 오류({_api_err}) — 이번 실행은 온라인 사전 확인을 건너뜁니다.")
            dict_flags = kept_flags

        # 온용어 API 캐싱 폴백(2단) — 우리말샘에도 없는 **기관 전문용어**(법령·정보통신·
        #   의학·전력·국방…)를 확인해 거짓 '검수 필요'를 더 줄인다. 우리말샘 뒤에 두는 건
        #   일반어를 먼저 걷어내 온용어 호출 수를 줄이기 위함(일일 5만 건 제한).
        #   실측(실문서 3건 504K자): 검수 대상 153건 중 12건 구제, 진짜 오탈자 오구제 0건.
        #   ⚠ 온용어엔 비표준 표기도 등재돼 있어(디지털컨텐츠) is_registered_onterm 안에
        #     norm_map/spelling_pairs 거부권 가드가 걸려 있다 — 설계도 §5-2.
        try:
            from onterm_api import available as _onterm_available
            _use_onterm = _onterm_available()
        except Exception:
            _use_onterm = False
        if _use_onterm and dict_flags and not self._stop.is_set():
            self.step_changed.emit("screening", "온용어 전문용어 사전 API로 확인 중…")
            # 조회 대상만 먼저 추린다 — is_likely_typo(kiwi)는 워커 스레드에서 직렬로.
            targets = [f for f in dict_flags if is_likely_typo(f[0])]
            rescued: set = set()
            if targets:
                # 순수 네트워크 I/O라 병렬화가 그대로 이득(직렬 0.5s/건 × 최대 74건 = 39초).
                #   onterm_api는 캐시 접근만 락으로 감싸고 네트워크는 밖에 두어 병렬을 허용한다
                #   (nikl_api는 호출 전체가 락 안이라 병렬화해도 소용없다 — 그래서 1단은 직렬).
                from concurrent.futures import ThreadPoolExecutor
                pool = ThreadPoolExecutor(max_workers=4)
                try:
                    futures = {pool.submit(is_registered_onterm, w): c
                               for w, c, _r in targets}
                    _n_t, _done = len(futures), 0
                    for fut, clean in futures.items():
                        if self._stop.is_set():
                            break
                        try:
                            if fut.result():
                                rescued.add(clean)
                        except Exception:
                            pass          # graceful — 확인 불가는 기존대로 플래그 유지
                        _done += 1
                        if _done % 5 == 0 or _done == _n_t:
                            self._band(17, 20, _done / _n_t,
                                       f"온용어 확인 중… {_done}/{_n_t}")
                finally:
                    # 취소 시 대기 중인 조회를 즉시 버린다(wait=True면 최대 수 초 지연).
                    pool.shutdown(wait=False, cancel_futures=True)
            if rescued:
                dict_flags = [f for f in dict_flags if f[1] not in rescued]
                log(f"  → 온용어 API: 기관 전문용어 {len(rescued)}건 확인·제외 (거짓 검수 방지)")
            try:
                from onterm_api import quota_exceeded as _onterm_quota
                if _onterm_quota():
                    log("  ⚠ 온용어 API 일일 한도(5만 건) 초과 — 이번 실행은 전문용어 확인을 건너뜁니다.")
            except Exception:
                pass

        def _make_flag(word: str, reason: str) -> Correction:
            """미등재어 '검수 필요' 카드(치환 아님 — original==corrected).

            카드 문구는 '오탈자 가능성'처럼 단정하지 않는다 — 안전망에 남는 건
            대개 고유명사·전문용어·미등재 외래어라 '오타로 단정'하면 교정 도구의
            신뢰를 해친다(사용자 피드백). '확인 권장'으로 톤을 낮춘다(AI 프롬프트
            컨텍스트 문자열은 그대로 두어 AI 동작에는 영향 없음)."""
            card_reason = reason.replace(
                "오탈자 가능성", "확인 권장\n— 고유명사 · 전문용어 등일 수 있습니다.")
            return Correction(
                original=word, corrected=word,
                reason=f"[검수] {card_reason}",
                source="dict_flag", color=HL_DICT,
                category="검수 필요", confidence="low",
            )

        self._emit_pct(20, "사전 스크리닝 완료")

        # [3] AI 교정 — Gemini 생성 엔진. API 키가 없으면 사용 불가.
        ai_list = []
        # [7.5] 실단어 검증에서 재사용한다(같은 엔진·같은 키). use_ai=False면 None으로 남아
        #   실단어 탐지도 함께 꺼진다 — 검증 없는 후보는 내보내지 않는다는 규칙 때문이다.
        engine = None
        if opts.get("use_ai", True) and not self._stop.is_set():
            config = ConfigLoader()
            api_key = config.get_gemini_key()
            engine = build_engine(api_key, logger=log)
            if engine is None:
                self.error.emit(
                    "교정 엔진을 사용할 수 없습니다.\n"
                    "Gemini API 키를 설정하세요 (config.ini [API] GEMINI_API_KEY).")
                return

            scope_typo    = opts.get("scope_typo", True)
            scope_spacing = opts.get("scope_spacing", True)
            scope_polish  = opts.get("scope_polish", False)

            scopes = []
            if scope_typo:    scopes.append("오탈자")
            if scope_spacing: scopes.append("띄어쓰기")
            if scope_polish:  scopes.append("윤문")
            label = "·".join(scopes) if scopes else "보완"

            self.step_changed.emit("ai", f"AI {label} 분석 중…")
            self._emit_pct(21, f"AI {label} 분석 준비 중…")

            # AI 단계는 청크당 4.1초 스로틀 + 호출 시간이라 이 파이프라인에서 가장 길다.
            #   엔진이 청크 진행률을 돌려주므로 20~70 구간을 그 비율로 채운다 — 예전처럼
            #   시작 40 / 끝 70 두 값만 찍으면 몇 분 동안 숫자가 멈춰 있다.
            #   ⚠ 메시지에 퍼센트를 넣지 말 것 — 풋터가 이미 '처리 중 (n%)'을 따로
            #     그리므로 서로 다른 두 숫자가 나란히 보인다(전체 % vs AI 단계 %).
            def _ai_progress(frac: float):
                self._band(21, 70, frac, f"AI {label} 분석 중…")

            ai_list = engine.check_scope(
                text, suspicious_words,
                scope_typo=scope_typo,
                scope_spacing=scope_spacing,
                scope_polish=scope_polish,
                logger=log, stop_event=self._stop,
                progress_cb=_ai_progress,
            )
            log(f"  → AI 교정 제안: {len(ai_list)}건")

            # AI 호출 실패 표출 — 과거엔 실패 청크가 '제안 0건'과 구분되지 않아
            #   네트워크 단절/키 무효/할당량 초과에도 '분석 완료'로 보였다(침묵 성공).
            #   전체 실패는 오류 레벨로, 부분 실패는 경고로 로그에 드러낸다(분석은 계속
            #   — 사전·규칙 교정은 유효하므로 중단하지 않는다).
            _cs = getattr(engine, "last_call_stats", None) or {}
            _cf, _ct = _cs.get("failed", 0), _cs.get("total", 0)
            if not self._stop.is_set():
                if _ct and _cf >= _ct:
                    log(f"  ✕ 오류: AI 분석 전체 실패 — {_cf}/{_ct} 청크 호출이 모두 실패했습니다. "
                        "네트워크 연결·API 키·사용량 한도를 확인하세요. "
                        "이번 결과는 사전·규칙 교정만 포함합니다.")
                elif _cf:
                    log(f"  ⚠ AI 청크 {_cf}/{_ct} 실패 — 해당 구간의 AI 제안이 누락됐을 수 "
                        "있습니다(사전·규칙 교정은 정상).")

            # AI(생성) 과교정 4종 가드 — core/ai_guards.py가 단일 출처(eval 골드셋과 공용).
            #   ① 비한글 잘라내기(Microseparometer,P) ② 괄호 구조 변경 ③ 영문 병기(재머→재머(jammer))
            #   ④ 캡션 인라인 대량삭제(Figure 1 캡션 통째 삭제). 전부 억제 방향(과교정 0).
            #   상세·실측은 ai_guards 모듈 docstring + memory safety-net-overflag-guards ③~③-d.
            ai_list, _ = ai_guards.filter_overcorrections(ai_list, logger=log)
            # ⑤의 예외 — 있을 수 없는 연도를 한 자리만 고친 '명백한 연도 오타'('2217년'→'2017년')는
            #   드롭 대신 검수 카드(2026-10-20 사용자 결정 — 명백하지 않은 숫자 변경은 계속 드롭).
            ai_list = ai_guards.demote_obvious_year_typo(ai_list, logger=log)
            # 문서 텍스트가 필요한 가드 — 부분조각 확장(소프트→소프트웨어·소규모·저→소규모·저매출·
            #   …소프트→…소프트 스킬): 문서에 이미 온전히 있는 더 긴 표기의 조각을 부풀린 과교정.
            #   조사형 등장('책임연구원으로')도 독립 사용으로 판정한다(책임연→책임연구원 차단).
            #   exists_fn: 진짜 잘림 오타('역가입자'→'지역가입자')는 드롭 대신 검수 카드(2026-10-20).
            ai_list = ai_guards.filter_redundant_expansions(
                ai_list, text, logger=log, exists_fn=lambda w: lookup_word(w)["exists"])
            # 글로서리 오적용 드롭 — 앞 청크 글로서리의 'A→B'를 A가 아닌 낱말에 적용한 교정
            #   ('복지지갑'→'보건복지부', 2026-10-20 장부 실측). 글로서리는 가드보다 먼저 쌓인다.
            ai_list = ai_guards.drop_glossary_misapplication(
                ai_list, getattr(engine, "last_glossary", None),
                exists_fn=lambda w: lookup_word(w)["exists"], logger=log)
            # 환각 '문서 내 일관성' 재띄어쓰기 드롭 — '수급자_사망의심자'→'수급자_사망 의심자'
            #   ("문서 내 일관성 유지" 사유)처럼 띄어 쓴 형태('사망 의심자')가 문서 어디에도
            #   없는데 일관성을 명분으로 분리한 AI 환각([M]이 밑줄 어절이라 못 잡음, 2026-07-21).
            ai_list = ai_guards.drop_hallucinated_consistency_respacing(ai_list, text, logger=log)
            # 조판부호 절단 조각 앞 덧붙임 드롭 — 각주가 본문 문장을 쪼개 '을 적용해…'처럼
            #   조사로 시작하는 조각이 되면 AI가 주어 없는 문장으로 보고 앞에 'TLS 1.3'을
            #   덧붙인다(사용자 보고 2026-07-30). 원문이 실재해 [9.5]도 통과하는 오탐이라
            #   추출 라인 분류(note_lines)로만 가른다.
            ai_list = ai_guards.drop_fragment_prefix_addition(
                ai_list, text, note_lines=note_lines, logger=log)
            # 원어 병기 명칭 치환 드롭 — '과학산업자원부(…DISR)'처럼 라틴 병기 괄호로
            #   정체가 고정된 명칭을 다른 명칭('산업통상자원부')으로 개명하는 AI 과교정
            #   차단(2026-07-14 보고, 자모거리≥4 + 병기 앵커).
            ai_list = ai_guards.drop_glossed_name_substitution(ai_list, text, logger=log)
            # 저자 선언 약칭 보호 — '한국가나다연구원(이하 가나다원)'처럼 저자가 괄호로
            #   정의한 약칭은 저자의 표기 결정이라 교정 대상이 아니다. ⚠ 반드시 [4.5]
            #   일관성 전파 **앞**에 둘 것 — 뒤에 두면 조사형 씨앗 하나가 bare형으로
            #   퍼져 46곳 전부가 카드가 된다(사용자 보고 2026-07-30).
            ai_list = ai_guards.drop_author_defined_abbrev_expansion(
                ai_list, text, logger=log)
            # 괄호 뒤 조사 받침 호응 보정 — AI가 조사 교체(격 판단)는 맞게 잡고 받침 형태를
            #   틀린 경우('가시성(visibility)가'→AI '…를') 괄호 앞 체언(가시성, 받침 ㅇ)에
            #   호응시켜 '을'로 보정(find_paren_josa와 동일 원칙의 결정론 fix-up, 2026-07-06).
            #   ⚠ 그 앞에서 AI가 닫는 부호 **안으로** 옮긴 조사('(표 2)을'→'(표 2를)')를 부호 밖으로
            #   되돌린다(2026-11-19) — 되돌려야 아래 보정이 그 카드를 '괄호 뒤 조사 교체'로 알아본다.
            ai_list = ai_guards.restore_closer_outside_josa(ai_list, logger=log)
            ai_list = ai_guards.fix_paren_josa_agreement(ai_list, text, logger=log)
            # 모호(헤지) 사유 강등 — AI가 "…로 보이나 … 권장함"처럼 확신 없는 판단을 남긴
            #   교정은 무조건 low 검수 카드로(자동 적용 금지, 사용자 지시 2026-07-03).
            #   Case A 변형이 canon confidence를 복사하므로 이 단계(원시 ai_list)에서 강등.
            ai_list = ai_guards.demote_hedged_corrections(ai_list, logger=log)
            # '관용 표기·관례' 주장 사유 강등 — AI가 실존 규범이 아닌 '관례/관용 표기'를
            #   근거로 대는 교정(기관명 개명 오교정 2건의 공통 패턴)은 low 검수 카드로
            #   (병기 괄호 없는 명칭 치환 변종의 마지막 그물, 사용자 지시 2026-07-14).
            ai_list = ai_guards.demote_convention_claims(ai_list, logger=log)
            # '문맥상' 판단 사유 강등 — AI가 규범이 아닌 '문맥/맥락'을 근거로 낱말을 지우거나
            #   바꾸는 교정('LH 주택공사의'→'LH의' 중복어 삭제 등)은 low 검수 카드로
            #   (중복 지적은 맞아도 삭제는 편집자 몫, 사용자 지시 2026-07-21).
            ai_list = ai_guards.demote_contextual_judgment(ai_list, logger=log)
            # 기관·부처 명칭 치환 강등 — AI는 학습 시점 이후의 개편·개명을 몰라 현행 명칭을
            #   옛 명칭으로 되돌린다('성평등가족부장관'→'여성가족부장관', 2026-07-21 보고).
            #   기관명 치환은 표기 교정이 아니라 사실 편집 → 자동 적용 금지, 편집자 검수.
            ai_list = ai_guards.demote_org_name_substitution(ai_list, logger=log)
            # ㉗ 등재 용어 치환 강등 — AI가 저자의 전문용어를 문서 다수형에 맞춰 '통일'한다
            #   ('지방정부'→'지방자치단체', 사유 "글로서리 규칙에 따른 용어 통일", 2026-08-03
            #   보고). 어휘 통일은 결정론이 못 대신하고 저자 권한이라 자동 적용만 막는다.
            #   ⚠ 드롭 아님 — 정당한 규범표기 교정 387쌍이 같은 모양이라(ai_guards ㉗ 주석).
            ai_list = ai_guards.demote_registered_term_substitution(
                ai_list, lambda w: lookup_word(w)["exists"], logger=log)
            # 문법·표현 재구성 강등 — 조사·어미·어절 구성을 바꾸는 교정은 오탈자·띄어쓰기
            #   경계를 넘은 편집 판단이라 high(자동 적용)로 두면 안 된다('결제하는 기능은'→
            #   '결제 기능은', '방향이 전제로 되어야'→'방향을 전제로 해야', 2026-07-30 보고).
            #   ⚠ 사유 문구가 아니라 **구조**로 판정한다(상세는 ai_guards ㉕ 주석).
            #   Case A 변형이 confidence를 복사하므로 반드시 [4.5] 일관성 전파 앞.
            #   exists_fn: 오탈자 교정 면제의 '영형태 지정사' 예외를 사전으로 정밀화한다.
            ai_list = ai_guards.demote_grammar_restructuring(
                ai_list, lambda w: lookup_word(w)["exists"], logger=log)
            # 낱말 삭제 강등 — '인증위험 기반'→'위험 기반'처럼 내용 낱말을 지우는 교정은
            #   중복 오타인지 저자의 전문용어인지 규칙으로 판단할 수 없다(2026-07-30 보고).
            #   인접 완전중복('그리고 그리고'→'그리고')만 명백한 오타로 보고 high 유지.
            #   exists_fn: ㉕와 공용인 철자 수정 carve-out(is_spelling_repair)에 쓰인다.
            ai_list = ai_guards.demote_word_deletion(
                ai_list, lambda w: lookup_word(w)["exists"], logger=log)
            # ㉘ 문장 경계 변경 강등 — 오탈자를 고치면서 문장이 끝나는 자리까지 옮기는 교정
            #   ('초점을 두었으다.'→'초점을 두었으나,' — 종결어미+마침표가 연결어미+쉼표로).
            #   ⚠ ㉕·㉖ **뒤**에 둘 것: 이 가드는 둘과 달리 is_spelling_repair 면제를 받지
            #   않으므로, 앞에 두면 ㉕·㉖이 볼 카드를 먼저 강등해 그쪽 로그가 비어 원인
            #   추적이 어려워진다(강등은 멱등이라 결과는 같다).
            ai_list = ai_guards.demote_sentence_boundary_change(ai_list, logger=log)
            # 신뢰도 '중간'(medium 등) 강등 — ⚠ 체인 **맨 끝**: 앞 가드들이 먼저 구체적 사유를 단다.
            ai_list = ai_guards.demote_uncertain_confidence(ai_list, logger=log)
        elif not opts.get("use_ai", True):
            log("  [AI] AI 분석 제외 모드 — Gemini 호출 없이 사전·규칙 검사만 수행합니다.")
        self._emit_pct(70, "AI 분석 완료" if opts.get("use_ai", True)
                       else "AI 분석 제외 — 사전·규칙 검사 진행")

        if self._stop.is_set():
            self.error.emit("사용자에 의해 취소되었습니다.")
            return

        # 로그 단순화 — 결정론 보강 패스([5.x]·[6]·[7])의 개별 'N건 추가' 라인을 모아
        #   끝에서 2줄(자동 적용/검토 필요)로 요약한다. (label, 건수) 누적.
        det_auto, det_review = [], []

        # ─────────────────────────────────────────────────────────
        # [4]~[7] 공용 보강 파이프라인 — 병합 → 일관성 → 사전 재검증 → 결정론 패스.
        #   'AI 분석 제외'(use_ai=False) 모드에서도 항상 수행한다(ai_list만 비어 있음).
        # ─────────────────────────────────────────────────────────
        # [4] 정렬 및 병합
        self.step_changed.emit("merge", "교정 목록 정렬 및 중복 제거 중…")
        self._emit_pct(71, "교정 병합 중…")
        merged = CorrectionMerger.merge(ai_list)
        log(f"  → 1차 확정 교정 항목: {len(merged)}건")
        # 생성(AI) 구간이 끝나고 검증(사전·결정론 규칙) 구간이 시작되는 경계.
        log("[사전+결정론규칙 검증 시작]")

        # [4.5] 문서 전체 일관성 강화 (청크 간 비결정성 보정)
        if merged and not self._stop.is_set():
            try:
                from core.consistency_pass import enforce_consistency
                before_n = len(merged)
                merged = enforce_consistency(merged, text, logger=log)
                added = len(merged) - before_n
                if added > 0:
                    log(f"  → 일관성 보정: 변형 단어 {added}건 자동 추가")
            except Exception as e:
                log(f"  [일관성] 후처리 실패 (스킵): {e}")
            self._emit_pct(73, "일관성 보정 완료")

        # [4.6] 사용자 사전 주입 — 사용자가 적은 교정을 목록에 넣고, 같은 자리에서
        #     보호에 걸리는 다른 교정을 즉시 걷어낸다.
        #     ⚠ 순서가 셋 다 이유가 있다:
        #       · [4.5] **뒤** — 일관성 패스는 청크 간 비결정성을 메우려고 변형(조사형 등)을
        #         복제해 퍼뜨린다. 사용자 사전 카드는 부분문자열로 이미 조사형까지 덮으므로
        #         앞에 두면 같은 자리에 카드가 두 벌 생긴다.
        #       · [5] **앞** — 뒤에 두면 사전 재검증이 끝난 목록에 끼어들어 검증을 못 받은
        #         카드가 섞인다(재검증은 사용자 사전 카드를 건드리지 않지만, 보호에 걸린
        #         다른 계층의 교정은 여기서 죽어야 [5.6]~[9]가 그 위에 쌓지 않는다).
        #       · 마지막 방어선은 직렬화 직전의 [9.7]이다 — 여기 이후에도 결정론 패스가
        #         계속 카드를 만들기 때문에, 이 한 번만으로는 보호가 완결되지 않는다.
        if udict is not None and not self._stop.is_set():
            ud_cards = udict.build_corrections(text, logger=log)
            # 사용자 사전이 이미 말한 원문은 다른 계층 카드보다 우선한다 — 같은 original을
            #   두 카드가 들고 있으면 적용 단계에서 어느 쪽이 이길지 정의되지 않는다.
            _ud_orig = {c.original for c in ud_cards}
            _shadowed = [c for c in merged if c.original in _ud_orig]
            if _shadowed:
                _sid = {id(c) for c in _shadowed}
                merged = [c for c in merged if id(c) not in _sid]
            merged.extend(ud_cards)
            if ud_cards:
                log(f"  [사용자 사전] 본문에서 찾은 등재 교정 {len(ud_cards)}건 추가 "
                    "(수락 상태로 표시됩니다)")
            if _shadowed:
                log(f"  [사용자 사전] 같은 원문을 다르게 고치려던 교정 {len(_shadowed)}건 대체")
            merged, _ud_dropped = udict.filter_conflicts(merged, logger=log)

        # [5] 사전 재검증 (3차) — 항상 수행 (DB 사용 가능 시).
        #     AI가 비표준어로 교정하면 confidence=low로 낮춰 과교정을 억제한다.
        if validator and validator.available and not self._stop.is_set():
            self.step_changed.emit("validate", "표준국어대사전 3차 재검증 중…")
            self._emit_pct(75, "사전 재검증 중…")
            merged = validator.validate(merged, stop_event=self._stop)
            # 조사 변형 간 신뢰도 통일 — 같은 단어인데 bare=low/조사형=high로 갈려
            # 자동적용 시 한쪽만 교정되는 불일치 방지(예: 훗가이도현 vs 훗가이도현의).
            try:
                from core.consistency_pass import reconcile_variant_confidence
                merged = reconcile_variant_confidence(merged, logger=log)
            except Exception as e:
                log(f"  [일관성] 신뢰도 통일 스킵: {e}")
            # 외래어 순화(파라미터→매개변수)는 맞춤법 교정이 아니라 표기 판단 → 제외(드롭).
            #   base(조사 제거) 둘 다 등재 표제어 + 글자 완전 상이(편집거리≥3·공유 2-gram 없음)일 때만.
            #   실단어 오류(결제↔결재·지향↔지양)는 글자 공유라 무영향. validate 이후 최종 신뢰도 확정.
            try:
                import nikl_dict as _nd_demote
                merged = ai_guards.drop_loanword_paraphrase(
                    merged, lambda w: _nd_demote.lookup_word(w)["exists"], logger=log)
                # 문맥 윤문의 '단어 교체'(하에→아래처럼 멀쩡한 단어를 유의어로) 차단 —
                #   저자 고유 표기 권한. 조사 추가(BMBF→BMBF의)는 부분문자열이라 보존.
                merged = ai_guards.drop_word_substitution_paraphrase(
                    merged, lambda w: _nd_demote.lookup_word(w)["exists"], logger=log)
                # 반표준화(등재 표준형→미등재 근접변이) 차단 — '실젯값'(등재)→'실제값'(미등재)
                #   처럼 표준형을 사전에 없는 사이시옷/받침 변이로 되돌리는 자기모순 AI 교정.
                #   ⚠ exists_fn은 반드시 '직접 표제어 조회'(lookup_word)여야 함 — 재검증이 놓친
                #   원인이 is_known_form(실제=NNG+값=NNG 복합어)이라 그걸 우회해야 발동한다.
                merged = ai_guards.drop_destandardizing_variant(
                    merged, lambda w: _nd_demote.lookup_word(w)["exists"], logger=log)
                # 규범형 → norm_map 비표준형 반전 차단 — '확인결괏값'→'확인 결과값'(2026-11-19). 위 가드는
                #   단일 어절·교정형 미등재만 봐서, 띄어쓰기가 섞이거나 비표준형이 우리말샘에 등재된 경우를 놓친다.
                merged = ai_guards.drop_norm_reversal(
                    merged, _nd_demote.batch_lookup_norm, logger=log)
            except Exception as e:
                log(f"  [순화] 외래어 순화 제외 스킵: {e}")

        self._emit_pct(77, "사내 용어 페어 검사 중…")
        # [5.6] 사내 용어 결정론 페어 — userdict.db(core.userdict)의 합의·큐레이터
        #     승인된 사내 비표준→표준 매핑(설계 역할 P). norm_map/eomun_pairs와 동일
        #     경로·형상이며 동형이의어 가드는 빌드타임(build_userdict_db.py)에 적용됨.
        #     ⚠ 국가 표준 우선 — 같은 토큰을 norm_map/eomun_pairs가 *다른* 값으로
        #     교정하면 사내 페어를 양보하고 충돌만 로깅한다(후속 [5.7]/[5.8]이 처리).
        #     userdict.db 부재/빈 스냅샷이면 batch가 {}라 자동 비활성(graceful).
        if not self._stop.is_set():
            try:
                from core import userdict as _ud
                import nikl_dict as _nd
                from core import eomun_rules as _er
                from core.consistency_pass import _strip_josa
                from core.josa_rules import reconcile_josa as _rj
                # ⚠ 등장 순 유일 목록(set 금지) — set 순회 순서는 프로세스마다 바뀌는 문자열 해시를
                #   따라가서, 같은 원고인데 실행마다 카드 **순서**가 달라졌다(2026-10-19 실측:
                #   20원고 중 11개, 내용은 동일). [5.7]·[5.8]도 같은 이유로 같은 목록을 쓴다.
                doc_eojeols = list(dict.fromkeys(re.findall(r"[가-힣]+", text)))
                bases = set(doc_eojeols)
                for w in doc_eojeols:
                    b = _strip_josa(w)
                    if b and len(b) >= 2:
                        bases.add(b)
                pair_map = _ud.batch_lookup_pair(bases)
                if pair_map:
                    # 국가 표준 우선 — 사내 페어가 매칭된 키만 norm_map/eomun과 대조
                    matched = set(pair_map.keys())
                    std_norm = _nd.batch_lookup_norm(matched)
                    std_eomun = _er.batch_lookup_eomun_pair(matched)
                    existing = {c.original for c in merged}
                    net, conflicts = [], 0
                    for w in doc_eojeols:
                        for key in (w, _strip_josa(w)):
                            norm = pair_map.get(key)
                            if not norm or norm == key:
                                continue
                            # 충돌: 국가 표준이 같은 키를 *다른* 값으로 교정 → 양보
                            std = std_norm.get(key) or std_eomun.get(key)
                            if std and std != norm:
                                conflicts += 1
                                # 개별 충돌은 불릿 상세로만 — 화면에는 아래 집계
                                #   '사내 용어 충돌 n건'만 나간다(로그 표기 규약).
                                log(f"      · 사내 용어 충돌 '{key}': 사내 '{norm}' vs "
                                    f"국가 표준 '{std}' → 국가 표준 우선")
                                break
                            # 받침이 바뀌면 뒤 조사도 호응시킨다([5.7]·[5.8]과 동일 — '스윕과'→'스위프와').
                            josa = _rj(norm, w[len(key):], orig_stem=key) if w.startswith(key) else ""
                            corrected = norm + josa
                            if w != corrected and w not in existing:
                                info = _ud.pair_info(key) or {}
                                rid = info.get("rule_id") or ""
                                cat = info.get("category") or "사내용어"
                                net.append(Correction(
                                    original=w, corrected=corrected,
                                    reason=(f"[사내 용어] '{key}'는 사내 표준 표기 '{norm}' 권장"
                                            + (f" ({rid})" if rid else "")),
                                    source="dict", color=HL_DICT,
                                    category=cat, confidence="high",
                                ))
                                existing.add(w)
                            break
                    if net:
                        merged.extend(net)
                        det_auto.append(("사내용어", len(net)))
                    if conflicts:
                        log(f"  → 사내 용어 충돌 {conflicts}건은 국가 표준 우선 적용")
            except Exception as e:
                log(f"  [사내 용어] 페어 스킵: {e}")

        self._emit_pct(79, "규범표기 정규화 중…")
        # [5.7] 규범표기 정규화 — 우리말샘 '규범 표기' 사전(norm_map)으로 비표준
        #     표기를 결정론적으로 교정한다(컨텐츠→콘텐츠, 수퍼마켓→슈퍼마켓,
        #     초콜렛→초콜릿 …). 비표준형도 사전엔 '등재'라 ②재검증·⑤안전망이 못 잡던
        #     사각지대를, 사전 사실에 근거해 high confidence로 메운다(설계: 사전=인프라).
        #     norm_map 테이블이 없는 구버전 DB에선 batch가 {}라 자동 비활성(graceful).
        if not self._stop.is_set():
            try:
                import nikl_dict as _nd
                from core.consistency_pass import _strip_josa
                from core.josa_rules import reconcile_josa as _rj
                doc_eojeols = list(dict.fromkeys(re.findall(r"[가-힣]+", text)))   # 등장 순([5.6] 주석)
                bases = set(doc_eojeols)
                for w in doc_eojeols:
                    b = _strip_josa(w)
                    if b and len(b) >= 2:
                        bases.add(b)
                norm_map = _nd.batch_lookup_norm(bases)
                if norm_map:
                    existing = {c.original for c in merged}
                    net = []
                    n_tie = n_unatt = 0
                    for w in doc_eojeols:
                        # 어절 자체 → 없으면 조사 제거형 순으로 매핑 조회
                        for key in (w, _strip_josa(w)):
                            norm = norm_map.get(key)
                            if not norm or norm == key:
                                continue
                            # 동형이의어 오매칭 차단(구글→귀글, 동기와→너새 등) — 빈출 강등으로도
                            #   못 막는 '검수 카드 자체가 오답'인 부류를 결정론 가드로 통째 제외.
                            if _nd.is_homograph_norm_key(key):
                                continue
                            # 등재 복합어 성분 가드 — key가 이 문서의 더 긴 등재 표제어의
                            #   부분이면(티어 ⊂ 톱티어) 규범표기 치환 보류(외래어 오교정 방지).
                            if _nd.is_registered_compound_component(key, doc_eojeols):
                                continue
                            # 용언 활용형 동형이의 가드 — '나올'(나오+ㄹ)이 명사 표제어
                            #   '나올(羅兀)→너울'로 오매칭되는 부류(짚고→집고 등 위험군
                            #   377건 실측). 문맥상 표준 용언의 활용형이면 치환 보류.
                            if _nd.is_verb_inflection_homograph(key, w, text):
                                continue
                            # 체언+조사 동형이의 가드 — '말이'(말+주격조사)가 방언 표제어
                            #   '말이→말니'로 오매칭되는 부류(앞이→앞니·신경이→싱경이 등
                            #   382건 형상, base 등재 173건 실측). 문맥이 체언+조사로
                            #   읽히면 치환 보류(낱말로 굳은 '키로'·'탱이'는 단일 형태소라 무영향).
                            if _nd.is_noun_josa_homograph(key, w, text):
                                continue
                            # 받침이 바뀌면 뒤 조사도 호응시킨다(스윕과→스위프와).
                            josa = _rj(norm, w[len(key):], orig_stem=key) if w.startswith(key) else ""
                            corrected = norm + josa
                            if w != corrected and w not in existing:
                                # 저자가 비표준형을 ≥_FREQ_INTENTIONAL회 반복하면 의도된 표기일
                                #   수 있다 → 자동적용(high) 대신 검수 카드(low)로 강등해 편집자가
                                #   판단(스윕 8회 사례, 사용자 결정). 사전 사실은 그대로 노출(완전
                                #   억제 아님). 빈도는 base 부분문자열 카운트(②와 동일 방식).
                                freq = text.count(key)
                                repeated = freq >= _FREQ_INTENTIONAL
                                reason = f"[규범표기] 규범표기인 '{norm}' 권장"
                                if repeated:
                                    reason += f"\n— 저자 '{key}' {freq}회 반복 → 사용자 결정 필요"
                                # 분석 확신도 — 1순위 문맥 읽기는 위 두 동형이의 가드를 통과했지만
                                #   **근접 대안 읽기**(core.doc_analysis.TIE_DELTA 이내)가 활용형·체언+조사로
                                #   읽으면, kiwi가 거의 같은 확신으로 '나올'·'말이' 부류로도 읽는 자리다.
                                #   지우지 않고 low로 내린다(가드 자체는 1순위로만 — 근접 대안까지 지우면
                                #   kiwi의 흔들림에 정당한 규범표기 카드를 잃는다).
                                tie = not repeated and (
                                    _nd.is_verb_inflection_homograph(key, w, text, near_tie=True)
                                    or _nd.is_noun_josa_homograph(key, w, text, near_tie=True))
                                # 미등재 규범 표기 — 등재 외래어를 사전 어디에도 없는 표기법 형태로
                                #   바꾸는 쌍('위젯'→'위짓' · '팔로워'→'폴로어')은 검수로(사용자 거절 집중).
                                unattested = (not repeated and not tie
                                              and _nd.is_unattested_loanword_norm(key, norm))
                                if tie:
                                    # `[검수]` 접두 = 가드 강등 표지(consistency_pass._guard_demoted가
                                    #   신뢰도 통일에서 되올리지 않는 열쇠).
                                    reason = (f"[검수] 규범표기인 '{norm}' 권장 → 사용자 결정 필요\n"
                                              "— 형태소 분석이 갈리는 자리(활용형·조사 결합으로도 읽힘)")
                                    n_tie += 1
                                elif unattested:
                                    reason = (f"[검수] 규범표기인 '{norm}' 권장 → 사용자 결정 필요\n"
                                              f"— '{norm}'은 사전 표제어가 아닌 표기법 형태 · 실제 쓰임 확인")
                                    n_unatt += 1
                                net.append(Correction(
                                    original=w, corrected=corrected,
                                    reason=reason,
                                    source="dict", color=HL_DICT,
                                    category="규범표기",
                                    confidence="low" if (repeated or tie or unattested) else "high",
                                ))
                                existing.add(w)
                            break
                    if net:
                        merged.extend(net)
                        _n_lo = sum(1 for c in net if c.confidence == "low")
                        if len(net) - _n_lo:
                            det_auto.append(("규범표기", len(net) - _n_lo))
                        if _n_lo - n_tie - n_unatt:
                            det_review.append(("규범표기(빈출)", _n_lo - n_tie - n_unatt))
                        if n_tie:
                            det_review.append(("규범표기(분석 갈림)", n_tie))
                        if n_unatt:
                            det_review.append(("규범표기(미등재 표기)", n_unatt))
            except Exception as e:
                log(f"  [규범표기] 정규화 스킵: {e}")

        self._emit_pct(80, "어문 규범 페어 검사 중…")
        # [5.8] 어문 규범 결정론 페어 — eomun.db(core.eomun_rules)의 검증된 비표준→규범
        #     매핑(설계 역할 B). norm_map과 동일 경로·형상이며 동형이의어 가드는 빌드타임에
        #     적용됨. 실증상 외래어·표준어 비표준형은 norm_map이 이미 커버하므로(B는 norm_map에
        #     양보) 여기선 그 사각의 소수 페어(예: 플랫홈→플랫폼)만 더한다. 근거 조항(rule_id)을
        #     reason에 인용한다. eomun.db 없으면 batch가 {}라 자동 비활성(graceful).
        if not self._stop.is_set():
            try:
                from core import eomun_rules as _er
                import nikl_dict as _nd
                from core.consistency_pass import _strip_josa
                from core.josa_rules import reconcile_josa as _rj
                doc_eojeols = list(dict.fromkeys(re.findall(r"[가-힣]+", text)))   # 등장 순([5.6] 주석)
                bases = set(doc_eojeols)
                for w in doc_eojeols:
                    b = _strip_josa(w)
                    if b and len(b) >= 2:
                        bases.add(b)
                pair_map = _er.batch_lookup_eomun_pair(bases)
                if pair_map:
                    existing = {c.original for c in merged}
                    net = []
                    n_tie = 0
                    for w in doc_eojeols:
                        for key in (w, _strip_josa(w)):
                            norm = pair_map.get(key)
                            if not norm or norm == key:
                                continue
                            # 동형이의어 오매칭 차단(norm_map과 동일 — 구글/동기와류).
                            if _nd.is_homograph_norm_key(key):
                                continue
                            # 등재 복합어 성분 가드(norm_map [5.7]과 동일 — 티어 ⊂ 톱티어).
                            if _nd.is_registered_compound_component(key, doc_eojeols):
                                continue
                            # 용언 활용형 동형이의 가드(norm_map [5.7]과 동일 — 나올/짚고류).
                            if _nd.is_verb_inflection_homograph(key, w, text):
                                continue
                            # 체언+조사 동형이의 가드(norm_map [5.7]과 동일 — 말이/앞이류).
                            if _nd.is_noun_josa_homograph(key, w, text):
                                continue
                            # 받침이 바뀌면 뒤 조사도 호응시킨다(스윕과→스위프와).
                            josa = _rj(norm, w[len(key):], orig_stem=key) if w.startswith(key) else ""
                            corrected = norm + josa
                            if w != corrected and w not in existing:
                                rid = _er.pair_rule_id(key) or ""
                                # 빈출(≥_FREQ_INTENTIONAL회) 비표준형은 검수 카드(low)로 강등 — [5.7]과 동일.
                                freq = text.count(key)
                                repeated = freq >= _FREQ_INTENTIONAL
                                reason = (f"[규범표기] '{key}'는 비표준 — 규범 표기 '{norm}' 권장"
                                          + (f" ({rid})" if rid else ""))
                                if repeated:
                                    reason += f" (저자 {freq}회 반복 — 검수 후 결정)"
                                # 분석 확신도 — 근접 대안 읽기가 동형이의로 읽으면 low([5.7]과 동일).
                                tie = not repeated and (
                                    _nd.is_verb_inflection_homograph(key, w, text, near_tie=True)
                                    or _nd.is_noun_josa_homograph(key, w, text, near_tie=True))
                                if tie:
                                    reason = "[검수] " + reason + " (형태소 분석이 갈리는 자리 — 검수 후 결정)"
                                    n_tie += 1
                                net.append(Correction(
                                    original=w, corrected=corrected,
                                    reason=reason,
                                    source="dict", color=HL_DICT,
                                    category="규범표기",
                                    confidence="low" if (repeated or tie) else "high",
                                ))
                                existing.add(w)
                            break
                    if net:
                        merged.extend(net)
                        _n_lo = sum(1 for c in net if c.confidence == "low")
                        if len(net) - _n_lo:
                            det_auto.append(("어문규범", len(net) - _n_lo))
                        if _n_lo - n_tie:
                            det_review.append(("어문규범(빈출)", _n_lo - n_tie))
                        if n_tie:
                            det_review.append(("어문규범(분석 갈림)", n_tie))
            except Exception as e:
                log(f"  [규범표기] 어문 규범 페어 스킵: {e}")

        # [5.8.3] 사이시옷 표기 — '최소값'→'최솟값'(빠짐)·'갯수'→'개수'(군더더기). 원문은 어느 사전에도
        #     없고 사이시옷을 더한(뺀) 형태가 표준국어대사전 표제어이며, 원고 문맥이 그 자리를 명사 경계로
        #     읽을 때만 낸다(core/saisiot.py — 규칙 추측 치환 아님). norm_map에 없어 [5.7]이 못 잡고,
        #     kiwi가 '최소/값'으로 읽어 안전망도 정상 복합어로 통과시키던 사각(2026-12-18 오류 보고).
        #     신뢰도는 [5.7]과 같은 틀: 기본 high · 빈출(≥_FREQ_INTENTIONAL) low · 근거가 우리말샘뿐이면
        #     (원문이 우리말샘엔 있음 — '자리수'는 다른 낱말 · 정답형이 우리말샘에만 있음) `[검수]` low.
        if not self._stop.is_set():
            try:
                from core import saisiot as _ss
                existing = {c.original for c in merged}
                # AI가 같은 교정을 냈으면 결정론 카드로 바꿔 끼운다([5.9]와 같은 이유 — AI 켬/끔 같은 카드).
                _ai_same = {}
                for _i, _c in enumerate(merged):
                    if _c.source == "ai_typo":
                        _ai_same.setdefault((_c.original, _c.corrected), _i)
                _taken = set()
                net = []
                n_rep = n_unsure = 0
                for w, fixed, why, _kind, unsure, keys in _ss.find_saisiot_fixes(text):
                    _i = _ai_same.get((w, fixed))
                    if w in existing and _i is None:
                        continue
                    freq = max((text.count(k) for k in keys), default=0)
                    repeated = not unsure and freq >= _FREQ_INTENTIONAL
                    if unsure:
                        reason = f"[검수] 사이시옷 — {why} → 사용자 결정 필요"
                        n_unsure += 1
                    else:
                        reason = f"[맞춤법] 사이시옷 — {why}"
                        if repeated:
                            reason += f"\n— 저자 '{keys[0]}' {freq}회 반복 → 사용자 결정 필요"
                            n_rep += 1
                    if _i is not None:
                        _taken.add(_i)
                    net.append(Correction(
                        original=w, corrected=fixed, reason=reason,
                        source="dict", color=HL_DICT, category="맞춤법",
                        confidence="low" if (unsure or repeated) else "high",
                    ))
                    existing.add(w)
                # ⚠ 인덱스는 이 단계 시작 때 잡은 것 — extend **전에** 지운다.
                if _taken:
                    merged[:] = [c for i, c in enumerate(merged) if i not in _taken]
                    log(f"  → 사이시옷 규칙과 같은 AI 교정 {len(_taken)}건 규칙 카드로 대체 "
                        "(AI를 끈 실행과 같은 카드)")
                if net:
                    merged.extend(net)
                    if len(net) - n_rep - n_unsure:
                        det_auto.append(("사이시옷", len(net) - n_rep - n_unsure))
                    if n_rep:
                        det_review.append(("사이시옷(빈출)", n_rep))
                    if n_unsure:
                        det_review.append(("사이시옷(우리말샘)", n_unsure))
            except Exception as e:
                log(f"  [맞춤법] 사이시옷 검사 스킵: {e}")

        # [5.8.5] 활용 어간 결정론 맞춤법 — '아니였으며'→'아니었으며'처럼 **활용 어간** 오류는
        #     norm_map/eomun_pairs(표제어 수준·정답형 사전 등재 가드)에 담기지 않는다(올바른
        #     활용형은 표제어가 아니라 guard에 폐기됨). core.spelling_pairs가 비표준 어간을
        #     부분문자열 치환으로 보완한다(거짓양성 0인 어간만 등재). 결정론·예외 없음 → high.
        if not self._stop.is_set():
            try:
                from core import spelling_pairs as _sp
                existing = {c.original for c in merged}
                net = []
                for orig, fixed, why in _sp.find_spelling_fixes(text):
                    if orig in existing:
                        continue
                    net.append(Correction(
                        original=orig, corrected=fixed,
                        reason=f"[맞춤법] {why}",
                        source="dict", color=HL_DICT,
                        category="맞춤법", confidence="high",
                    ))
                    existing.add(orig)
                if net:
                    merged.extend(net)
                    det_auto.append(("맞춤법", len(net)))
            except Exception as e:
                log(f"  [맞춤법] 활용 어간 페어 스킵: {e}")

        self._emit_pct(81, "조사 호응 검사 중…")
        # [5.9] 받침 호응 조사 — 괄호 설명 뒤 조사를 괄호 앞 체언의 받침에 호응시킨다
        #     (영상(15초, 30초)는 → 영상(15초, 30초)은). 받침 규칙은 결정론이라 high.
        if not self._stop.is_set():
            try:
                from core import josa_rules as _jr
                existing = {c.original for c in merged}
                net = []
                # ★AI 카드가 결정론과 **같은 교정**(원문·교정문 모두 같음)이면 그 자리는 결정론 카드가
                #   맡는다(2026-11-19) — 건너뛰지 않고 그 AI 카드를 결정론 카드로 바꿔 끼운다.
                #   받침이 어긋난 조사는 kiwi가 조사로 못 읽어(1글자 NNG) ㉕가 AI의 같은 교정을 '문법
                #   재구성'으로 low 강등한다. ㉕ 주석대로 받침 호응은 결정론 몫인데, 예전엔 원문이 이미
                #   있다는 이유로 결정론이 빠져 **AI를 켜면 high가 low로 떨어졌다**(코퍼스: 운영비을·
                #   비행부대을·사례관리팀와 — AI 끔 high / AI 켬 low). 교정이 **다르면** 지금처럼 AI가 먼저다.
                _ai_same = {}
                for _i, _c in enumerate(merged):
                    if _c.source == "ai_typo":
                        _ai_same.setdefault((_c.original, _c.corrected), _i)
                _taken = set()

                def _take_over(orig, fixed):
                    """AI가 같은 교정을 냈으면 그 카드를 결정론이 맡는다(True) — 끝에서 지운다."""
                    i = _ai_same.get((orig, fixed))
                    if i is None or i in _taken:
                        return False
                    _taken.add(i)
                    return True

                # AI(ai_typo)가 같은 조사 지점을 이미 교정했으면 스킵 — AI는 격 변경
                #   ('가'→'을')까지 판단하고 받침 형태는 fix_paren_josa_agreement가 이미
                #   보정했으므로, 받침만 맞추는 이 카드가 겹치면 충돌(검수 겹침 shadow·
                #   자동 적용 실패 항목)만 남긴다(사용자 보고 2026-07-06 '가시성(visibility)가').
                #   판정: 이 카드의 조사 위치(원문 끝 글자)가 AI 원문 span 안에 있는가.
                _ai_spans = []
                for _c in merged:
                    if _c.source == "ai_typo" and _c.original:
                        _p = text.find(_c.original)
                        if _p >= 0:
                            _ai_spans.append((_p, _p + len(_c.original)))
                for orig, fixed in _jr.find_paren_josa(text):
                    _took = _take_over(orig, fixed)
                    if orig in existing and not _took:
                        continue
                    _p = text.find(orig)
                    if not _took and _p >= 0 and _ai_spans:
                        _j = _p + len(orig) - 1     # 조사(마지막 글자) 위치
                        if any(s <= _j < e for s, e in _ai_spans):
                            continue
                    noun = orig.split("(", 1)[0].rstrip()
                    net.append(Correction(
                        original=orig, corrected=fixed,
                        reason=f"[맞춤법] 괄호 앞 체언 '{noun}'의 받침에 조사를 호응",
                        source="dict", color=HL_DICT,
                        category="맞춤법", confidence="high",
                    ))
                    existing.add(orig)
                # 괄호 없는 일반 어절의 받침 호응 조사 — '필드을'→'필드를'(필드 받침 없음 → 를).
                #   kiwi 가드(앞 체언·어미 제외)로 '있는'·'가을' 등 거짓양성을 막는다(실문서 0 검증).
                net_bj_review = []
                for orig, fixed in _jr.find_batchim_josa(text):
                    if orig in existing and not _take_over(orig, fixed):
                        continue
                    # '과→와' 방향만 검수 카드 — 받침 없는 체언 뒤의 '과'는 오탈자('항공유과 비교')와
                    #   낱말 끝음절 '과(課·科)'(문장 속 부서명 '디지털정부과 담당자')가 같은 모양이고,
                    #   find_batchim_josa의 표제어·줄 끝·인명 가드를 지나도 부서명이 남는다(2026-10-19
                    #   코퍼스: 이 방향 정탐 2건뿐). 나머지 조사 방향은 낱말 끝음절로 흔하지 않아 high 유지.
                    _d = next((i for i, (a, b) in enumerate(zip(orig, fixed)) if a != b), -1)
                    if _d >= 0 and orig[_d] == "과" and fixed[_d] == "와":
                        net_bj_review.append(Correction(
                            original=orig, corrected=fixed,
                            reason="[검수] 체언 받침에 조사를 호응 (받침 없음→와)\n"
                                   "— '…과'가 부서·학과 이름의 끝 글자라면 그대로 둡니다",
                            source="dict", color=HL_DICT,
                            category="맞춤법", confidence="low",
                        ))
                        existing.add(orig)
                        continue
                    net.append(Correction(
                        original=orig, corrected=fixed,
                        reason="[맞춤법] 체언 받침에 조사를 호응 (받침 없음→를/는/가/와)",
                        source="dict", color=HL_DICT,
                        category="맞춤법", confidence="high",
                    ))
                    existing.add(orig)
                # 숫자 뒤 조사 — '1를'→'1을'(숫자의 한자어 읽음에 호응, 2026-11-19 사용자 피드백).
                #   find_batchim_josa는 한글 음절의 받침만 읽어 숫자 뒤를 못 본다. AI가 그 조사 자리를
                #   이미 다뤘으면 건너뛴다(괄호 조사와 같은 원칙 — 등장은 부분 문자열이라 **모든** 등장).
                #   앞말이 외래어라 영어로 읽힐 수 있고 받침이 갈리면('시즌 3를') low 검수(사용자 결정).
                _ai_cover = set()
                for _c in merged:
                    if _c.source == "ai_typo" and _c.original:
                        _p = text.find(_c.original)
                        while _p >= 0:
                            _ai_cover.update(range(_p, _p + len(_c.original)))
                            _p = text.find(_c.original, _p + 1)
                net_num, net_num_review = [], []
                for orig, fixed, conf, sino, en_off in _jr.find_number_josa(
                        text, covered_fn=_ai_cover.__contains__):
                    if orig in existing and not _take_over(orig, fixed):
                        continue
                    _jong = _jr._jongseong(sino[-1])
                    _bat = ("받침 없음" if _jong == 0 else "ㄹ받침" if _jong == 8 else "받침 있음")
                    _new = next((j for j in ("으로", "로", "은", "는", "이", "가", "을", "를", "과", "와")
                                 if fixed.endswith(j)), "")      # 표시용 — 교정 조사
                    if conf == "low":
                        net_num_review.append(Correction(
                            original=orig, corrected=fixed,
                            reason=f"[검수] 숫자 읽음에 조사를 호응 ('…{sino}' {_bat}→{_new})\n"
                                   f"— 앞말과 함께 영어로 읽는다면('…{en_off}') 그대로 둡니다",
                            source="dict", color=HL_DICT,
                            category="맞춤법", confidence="low",
                        ))
                    else:
                        net_num.append(Correction(
                            original=orig, corrected=fixed,
                            reason=f"[맞춤법] 숫자 읽음에 조사를 호응 ('…{sino}' {_bat}→{_new})",
                            source="dict", color=HL_DICT,
                            category="맞춤법", confidence="high",
                        ))
                    existing.add(orig)
                # 단독으로 떨어진 조사 붙이기 — '수요 를'→'수요를', '세종 으로'→'세종으로'.
                #   '을/를/으로'는 단독 단어가 될 수 없어 떨어져 있으면 100% 붙여야 할
                #   조사다(미탐 보고 2회 — 수요 를 2026-06-30, 세종 으로 2026-07-03).
                #   '으로'는 앞 체언 받침에 호응(학교 으로→학교로). 결정론 → high.
                for orig, fixed in _jr.find_orphan_josa(text):
                    if orig in existing and not _take_over(orig, fixed):
                        continue
                    net.append(Correction(
                        original=orig, corrected=fixed,
                        reason="[맞춤법] 홀로 떨어진 조사('을/를/으로')는 앞 체언에 붙여 씀",
                        source="dict", color=HL_DICT,
                        category="맞춤법", confidence="high",
                    ))
                    existing.add(orig)
                # 공동격 조사 중복('…과 와 지역') — 앞 어절이 이미 과/와(조사)로 끝나는데
                #   단독 '와/과' 어절이 또 옴 → 삭제 제안. AI가 비결정적으로 잡던 유형의
                #   결정론 백스톱(2026-07-02). 삭제 교정이라 저신뢰 '검수 카드'로만 노출.
                net_dup = []
                for orig, fixed in _jr.find_duplicate_comitative_josa(text):
                    if orig in existing and not _take_over(orig, fixed):
                        continue
                    net_dup.append(Correction(
                        original=orig, corrected=fixed,
                        reason="[검수] 조사 중복 의심\n"
                               "— 앞 어절이 이미 '과/와'로 끝남",
                        source="dict", color=HL_DICT,
                        category="맞춤법", confidence="low",
                    ))
                    existing.add(orig)
                # 결정론이 맡은 AI 카드를 지운다 — ⚠ 인덱스는 이 단계 시작 때 잡은 것이라 아래
                #   extend **전에** 지울 것(이 단계는 그 사이 merged를 바꾸지 않는다).
                if _taken:
                    merged[:] = [c for i, c in enumerate(merged) if i not in _taken]
                    log(f"  → 결정론 조사 규칙과 같은 AI 교정 {len(_taken)}건 규칙 카드로 대체 "
                        "(AI를 끈 실행과 같은 카드)")
                if net:
                    merged.extend(net)
                    det_auto.append(("받침조사", len(net)))
                if net_bj_review:
                    merged.extend(net_bj_review)
                    det_review.append(("받침조사", len(net_bj_review)))
                if net_num:
                    merged.extend(net_num)
                    det_auto.append(("숫자조사", len(net_num)))
                if net_num_review:
                    merged.extend(net_num_review)
                    det_review.append(("숫자조사", len(net_num_review)))
                if net_dup:
                    merged.extend(net_dup)
                    det_review.append(("조사중복", len(net_dup)))
            except Exception as e:
                log(f"  [조사] 받침 호응 스킵: {e}")

        # [5.10] 괄호 짝 맞추기 — 여는/닫는 괄호 한쪽이 빠진 묶음표를 보완한다
        #     (리플렛(외로움안녕 → …) / 고립예방센터) → (고립예방센터)). 글머리표
        #     라벨('예)·1)·가)')은 의도된 표기라 제외. 괄호 한 짝만 삽입(글자 불변=환각 0)
        #     하지만 '어디에' 넣을지는 휴리스틱이라 저신뢰 '검수 카드'로만 노출(자동수정 아님).
        if not self._stop.is_set():
            try:
                from core import bracket_rules as _br
                existing = {c.original for c in merged}
                net = []
                for orig, fixed, why in _br.find_unbalanced_brackets(text):
                    if orig in existing:
                        continue
                    net.append(Correction(
                        original=orig, corrected=fixed,
                        reason=f"[검수] {why}",
                        source="punct", color=HL_DICT,
                        category="문장부호", confidence="low",
                    ))
                    existing.add(orig)
                if net:
                    merged.extend(net)
                    det_review.append(("괄호", len(net)))
                # 따옴표 짝 맞추기 — 짝 없는 닫는 따옴표에 여는 짝 보완
                #   ('…천인계획(千人計劃)'과' → ''천인계획(千人計劃)'과', 미탐 보고 2026-07-03).
                #   괄호와 동일 패턴(삽입만·위치 휴리스틱) → 저신뢰 검수 카드.
                from core import quote_rules as _qr
                net_q = []
                for orig, fixed, why in _qr.find_unpaired_quotes(text):
                    if orig in existing:
                        continue
                    net_q.append(Correction(
                        original=orig, corrected=fixed,
                        reason=f"[검수] {why}",
                        source="punct", color=HL_DICT,
                        category="문장부호", confidence="low",
                    ))
                    existing.add(orig)
                if net_q:
                    merged.extend(net_q)
                    det_review.append(("따옴표", len(net_q)))
                # 따옴표 **방향 오류** — 여닫이를 뒤집어 쓴 원고(’성과‘ → ‘성과’).
                #   사용자 보고 2026-08-05: 이런 원고에서 모양만 보는 띄어쓰기 규칙이
                #   한 인용의 닫는 따옴표와 다음 인용의 여는 따옴표를 짝으로 오인해
                #   엉뚱한 공백 카드를 냈다. 원인(부호 방향) 쪽을 카드로 낸다.
                #   ⚠ 이 규칙만 글자(따옴표 두 개)를 바꾸므로 반드시 저신뢰 검수 카드.
                net_r = []
                for orig, fixed, why in _qr.find_reversed_quotes(text):
                    if orig in existing:
                        continue
                    net_r.append(Correction(
                        original=orig, corrected=fixed,
                        reason=f"[검수] {why}",
                        source="punct", color=HL_DICT,
                        category="문장부호", confidence="low",
                    ))
                    existing.add(orig)
                if net_r:
                    merged.extend(net_r)
                    det_review.append(("따옴표방향", len(net_r)))
                    log(f"  [문장부호] 따옴표 방향 반대 {len(net_r)}건 추가")
                # 군더더기 쉼표 — '“…묻다”,와'→'“…묻다”와'(닫는 부호 뒤 조사 앞 쉼표 삭제),
                #   'Gemini,등'→'Gemini 등'('등' 앞 쉼표를 띄어쓰기로). 쉼표 뒤 띄움 규칙([7])이
                #   '띄우면 오교정'이라 빼 두는 자리를 여기서 바로잡는다(사용자 확인 2026-10-22).
                #   쉼표라는 글자를 바꾸므로 띄어쓰기가 아니라 문장부호 검수 카드.
                from core import spacing_rules as _sr_c
                net_c = []
                for orig, fixed, why in _sr_c.find_stray_commas(text):
                    if orig in existing:
                        continue
                    net_c.append(Correction(
                        original=orig, corrected=fixed,
                        reason=f"[검수] {why}",
                        source="punct", color=HL_DICT,
                        category="문장부호", confidence="low",
                    ))
                    existing.add(orig)
                if net_c:
                    merged.extend(net_c)
                    det_review.append(("쉼표", len(net_c)))
            except Exception as e:
                log(f"  [문장부호] 괄호·따옴표 짝 맞추기 스킵: {e}")

        self._emit_pct(82, "사전 안전망 검사 중…")
        # [6] 사전 안전망 — AI(선택 레이어)가 손대지 않은 미등재어를 '검수 필요'
        #     카드로 노출한다. 사전 탐지가 기본 베이스이므로, AI가 미묘한 오타
        #     (예: '상담채녈')를 놓쳐도 반드시 사용자 눈에 띈다. 자동수정이 아니라
        #     (original==corrected) → HWP 미수정, 검토 카드·정오표용.
        # '다른 교정이 이미 다룸'(covered)으로 눌러 둔 카드 보관소 — [9.6]에서 되살릴 수 있게 남긴다.
        #   ⚠ 여기 담기는 건 **다른 모든 관문을 통과한** 완성된 카드다(억제 사유가
        #   오직 covered 하나인 것). 그래야 [9.6]이 판정 로직을 복제하지 않는다.
        held_flags = []
        if dict_flags and not self._stop.is_set():
            _is_covered = _flag_cover(merged)
            net = []
            skipped_noise = 0
            # 조직 예외(무교정 화이트리스트, scope='all') — 조직이 승인한 표기는 비등재라도
            #   '검수 필요' 카드로 띄우지 않는다(설계 E ⑤). DB 부재/빈 스냅샷이면 빈 집합 → 무영향.
            try:
                from core import userdict as _ud
                _ud_exc = _ud.exception_set("all")
            except Exception:
                _ud_exc = frozenset()
            excepted = 0
            skipped_freq = 0
            skipped_covered = 0
            # 저자 선언 약칭('(이하 가나다원)')도 검수 카드에서 뺀다 — 미등재라도 저자가
            #   정의한 표기다. 빈출 가드가 대개 함께 잡지만, 선언만 하고 2회 이하만
            #   쓰인 약칭은 빈출 가드를 통과하므로 여기서 명시적으로 막는다.
            try:
                _abbrevs = ai_guards.author_defined_abbreviations(text)
            except Exception:
                _abbrevs = frozenset()
            skipped_abbrev = 0
            # 한자 병기 독음('戴彧虹(대욱홍)'의 '대욱홍')도 검수 카드에서 뺀다 — 저자가
            #   바로 앞에 원어를 적어 둔 음역이지 표제어를 확인할 어휘가 아니다(㉙).
            #   실측(中國科學院 보고서 69K자): dict_flags 225건 중 71건이 이 부류.
            #   ⚠ 반대 방향 '한글(漢字)'은 한글이 본문이므로 대상 아님 — 같은 문서의
            #   '과교융합(科教融合)'은 그대로 카드로 남는다.
            try:
                _hanja_gloss = ai_guards.hanja_gloss_readings(text)
            except Exception:
                _hanja_gloss = frozenset()
            skipped_gloss = 0
            # 원어를 병기한 음역('힝스턴(Hinxton)'·'첸쉐선(钱学森)')·'(주)'가 붙은 회사 이름도 뺀다(㉚).
            #   번역('내각보(Cabinet Office)')과 한자어 본문('과교융합(科教融合)')은 계속 검사한다.
            try:
                import nikl_dict as _nd
                _marked = ai_guards.author_marked_names(text, _nd.sino_korean_syllables())
            except Exception:
                _marked = frozenset()
            skipped_marked = 0
            # 빈도 가드 — 문서에서 여러 번 반복되는 미등재어는 작가 의도 용어
            #   (외래어·전문용어·고유명사·브랜드명)일 확률이 압도적이다(사용자 보고
            #   #2: '바이오' 16회). 진짜 오탈자는 보통 1~2회에 그치고, 빈출어는 AI가
            #   여러 번 마주쳐 이미 검토했을 가능성이 높다 — 즉 안전망(⑤)의 실효는
            #   '드물게 등장해 AI가 놓치기 쉬운' 어휘에 있다. 빈출 미등재어를 검수
            #   카드에서 빼 카드 신뢰도를 지킨다(자동수정 무관 — 카드만 안 띄움).
            #   ⚠ AI 후보 추출(extract_suspicious_words)은 그대로 — AI는 빈출어도 본다.
            #   부분문자열 카운트라 '바이오'가 '바이오매스' 안에 들어도 같은 용어로 집계.
            #   조사를 떼어 base로 세서 '열산화안정성이'(조사형 1회)도 base '열산화안정성'
            #   (4회)으로 묶여 같은 용어로 억제된다(조사변형 누수 방지).
            #   임계치는 모듈 상수 _FREQ_INTENTIONAL(규범표기 강등 [5.7]/[5.8]과 공유).
            try:
                from core.consistency_pass import _strip_josa as _freq_strip
            except Exception:
                _freq_strip = lambda w: w
            # 미등재어 한 건마다 kiwi 형태소·빈도 판정이 붙어 건수에 비례해 오래 걸린다
            #   → 구간 82~86을 채우며 진행(진행률 설계는 _emit_pct 주석 참조).
            _n_dict = len(dict_flags)
            for _i_flag, (word, clean, reason) in enumerate(dict_flags):
                if _i_flag % 10 == 0:
                    self._band(82, 86, _i_flag / _n_dict,
                               f"사전 안전망 검사 중… {_i_flag}/{_n_dict}")
                # 다른 교정(AI·결정론)이 이 어휘를 이미 다뤘으면 카드를 누른다(판정은 _flag_cover).
                #   ⚠ 여기서 `continue`로 **버리면 안 된다** — 근거가 된 AI 교정이
                #   [8](조사 변형 정리)·[9.5](본문·문서 대조)에서 **나중에 드롭될 수 있고**,
                #   그러면 그 낱말은 AI 카드도 사전 카드도 없이 통째로 사라진다
                #   (실측 2026-07-31: '재산관'과 판권면의 인쇄소명이 이렇게 소멸. 어느 낱말이
                #   사라지는지가 AI 실행마다 달라 재현조차 어려웠다). 판정은 끝까지 하고
                #   보관만 해 두었다가 [9.6]에서 커버가 풀렸는지 다시 본다.
                _covered_now = _is_covered(clean)
                # 문서에서 반복되는 미등재어 → 작가 의도 용어로 보고 카드 제외
                _fbase = _freq_strip(clean) or clean
                if clean and max(text.count(clean), text.count(_fbase)) >= _FREQ_INTENTIONAL:
                    skipped_freq += 1
                    continue
                # 저자가 '(이하 …)'로 선언한 약칭 → 저자 표기이므로 카드 제외
                if _abbrevs and (clean in _abbrevs or _fbase in _abbrevs):
                    skipped_abbrev += 1
                    continue
                # 한자 병기 독음('漢字(한글)') → 저자가 단 음역이므로 카드 제외(㉙)
                if _hanja_gloss and (clean in _hanja_gloss or _fbase in _hanja_gloss):
                    skipped_gloss += 1
                    continue
                # 원어 병기 음역·회사 이름 → 저자가 정체를 밝혀 둔 고유명사이므로 카드 제외(㉚)
                if _marked and (clean in _marked or _fbase in _marked):
                    skipped_marked += 1
                    continue
                # 따옴표로 영문과 붙은 한글 오타(예: 캐나가"Say)는 혼합 토큰이라 필터가
                #   통째로 제외했다 → **따옴표가 섞인 경우에만** 한글 런만 떼어 검사·표시한다.
                #   (숫자·괄호 결합 '1인가구'·'콘텐츠(키메세지)'는 따옴표가 없어 무영향 = 무회귀.)
                flag_word = word
                if re.search(r"[\"“”'‘’]", word):
                    runs = re.findall(r"[가-힣]+", word)
                    flag_word = max(runs, key=len) if runs else word
                # ★ 등재어 오플래그 근절 — 최종 사전 재확인(불변식: 사전에 있는 단어는
                #   절대 '어느 사전에도 없음' 카드가 되지 않는다). clean이 은닉문자·정규화
                #   경합·인코딩 이상으로 깨져 미등재로 잘못 판정돼도, flag_word의 NFC 표제어
                #   (또는 그 활용형)가 사전에 있으면 카드를 만들지 않는다. 원인 진단을 위해
                #   flag_word≠clean일 때 코드포인트를 로그로 남긴다(사용자 보고: 등재어
                #   '상용화'가 미등재로 플래그 — NFD 단독으론 재현 불가, 문자 이상 추적용).
                _fw_nfc = unicodedata.normalize("NFC", flag_word)
                _fw_real = lookup_word(_fw_nfc)["exists"]
                if not _fw_real:
                    try:
                        from core import morph as _mchk
                        # ⚠ `single_char_tail_ok=False` — **스크리닝 게이트
                        #   (nikl_dict.extract_suspicious_words)와 반드시 같은 엄격도**여야
                        #   한다. 이 재확인이 더 관대하면 스크리닝이 내린 판정을 조용히
                        #   뒤집어, 어느 로그에도 남지 않고 카드가 사라진다. 실제로 그랬다:
                        #   '등재어 + 1글자 명사' 사각을 스크리닝에서 막았는데(2026-07-30)
                        #   여기서 기본값(관대)으로 다시 구제해 `재산관`('재산과'의 오타)이
                        #   여전히 미탐됐다(사용자 재보고 2026-07-31). 이 호출은 검수 카드
                        #   생성 여부를 정하는 **게이트**이지 가드·재검증 경로가 아니다.
                        _fw_real = _mchk.available() and _mchk.is_known_form(
                            _fw_nfc, lambda x: lookup_word(x)["exists"],
                            single_char_tail_ok=False)
                        # 문맥 재확인 — 어절 단독 분석은 '맺은'(관계를 맺은)을 통째 명사(NNG)로 읽어
                        #   '사전에 없음' 카드를 냈다(2026-10-19 코퍼스). 문서 속 등장을 앞뒤 창으로 다시
                        #   보아 용언 활용형이고 그 기본형이 표제어면 등재어로 본다.
                        if not _fw_real and _mchk.available():
                            _lem = _mchk.verb_inflection_lemma(text, _fw_nfc)
                            _fw_real = bool(_lem) and lookup_word(_lem)["exists"]
                    except Exception:
                        _fw_real = False
                if _fw_real:
                    if re.sub(r"[^가-힣]", "", flag_word) != _fw_nfc:
                        _cps = " ".join(f"U+{ord(ch):04X}" for ch in flag_word)
                        log(f"  ⚠ 사전 등재어 오플래그 억제: {flag_word!r} "
                            f"(clean={clean!r}, NFC={_fw_nfc!r}, 코드포인트=[{_cps}])")
                    skipped_noise += 1
                    continue
                # 조직 예외(무교정 화이트리스트) → 검수 카드 억제(설계 E ⑤)
                if _ud_exc and (clean in _ud_exc
                                or re.sub(r"[^가-힣]", "", flag_word) in _ud_exc):
                    excepted += 1
                    continue
                # 보수적 노이즈 필터 — 고유명사·외래어·정상 복합어는 검수 카드에서 제외.
                #   (진짜 오타만 남김. 자동수정이 아니므로 놓쳐도 AI 교정엔 영향 없음)
                if len(re.sub(r"[^가-힣]", "", flag_word)) < 2 or not is_likely_typo(flag_word):
                    skipped_noise += 1
                    continue
                if _covered_now:
                    skipped_covered += 1
                    held_flags.append((clean, _make_flag(flag_word, reason)))
                else:
                    net.append(_make_flag(flag_word, reason))
            if skipped_freq:
                log(f"  → 빈출 미등재어 {skipped_freq}건 검수 카드 제외 "
                    f"(반복 {_FREQ_INTENTIONAL}회+ = 작가 의도 용어로 판단)")
            if skipped_abbrev:
                log(f"  → 저자 선언 약칭 {skipped_abbrev}건 검수 카드 제외 "
                    f"('(이하 …)' 정의 표기)")
            if skipped_gloss:
                log(f"  → 한자 병기 독음 {skipped_gloss}건 검수 카드 제외 "
                    f"('漢字(한글)' 형태의 저자 음역)")
            if skipped_marked:
                log(f"  → 원어 병기 고유명사 {skipped_marked}건 검수 카드 제외 "
                    f"(원어를 적어 둔 음역 · '(주)'가 붙은 회사 이름)")
            # ⚠ **나머지 억제 사유도 반드시 남긴다.** 집계만 하고 로그가 없으면 미등재어가
            #   어느 단계에서 사라졌는지 사후 추적이 불가능하다 — `재산관` 미탐
            #   (2026-07-31)이 정확히 이 구멍이었다. 스크리닝은 통과했는데 여기
            #   skipped_noise로 조용히 빠져, 로그·집계 어디에도 흔적이 없었다.
            #   억제 자체는 정상 동작이므로 사유별 '건수'만 한 줄로 남긴다.
            #   화면엔 합계만 나가고(_RULES) 사유별 내역은 원문 로그에 남는다 —
            #   '진단은 보존, 화면만 정리'라는 이 저장소의 표준 방식.
            if skipped_covered or skipped_noise or excepted:
                _sup = []
                if skipped_covered:
                    _sup.append(f"다른 교정이 이미 다룸 {skipped_covered}")
                if skipped_noise:
                    _sup.append(f"등재어·정상복합어·인명 판정 {skipped_noise}")
                if excepted:
                    _sup.append(f"조직 예외 {excepted}")
                log(f"  → 미등재어 검수 카드 억제 "
                    f"{skipped_covered + skipped_noise + excepted}건 "
                    f"({' · '.join(_sup)})")
            if net:
                merged.extend(net)
                det_review.append(("사전안전망", len(net)))

        self._emit_pct(87, "띄어쓰기 백스톱 검사 중…")
        # [7] 띄어쓰기 백스톱 — AI가 놓친 '붙여쓰기→띄어쓰기' 누락을 kiwi 자동
        #     띄어쓰기로 재산출해 '검수 필요'(저신뢰) 카드로 노출한다. kiwi.space는
        #     공백만 삽입하고 글자는 바꾸지 않아(환각 0) 과교정 위험이 없다. 자동수정이
        #     아니라 사람 검토용(confidence=low → auto_apply 시 자동 제외, 정오표엔 '검수').
        #     설계 ⑤ 사전 안전망과 같은 패턴(AI가 놓친 것을 검수로 노출).
        if opts.get("scope_spacing", True) and not self._stop.is_set():
            try:
                from core import morph as _morph
                sp_cards = []
                existing = {c.original for c in merged}   # 중복 카드 방지(kiwi·부호 공용)
                if _morph.available():
                    from core.consistency_pass import _strip_josa
                    import nikl_dict as _nd
                    _dict_ok = bool(validator and validator.available)
                    # 조직 예외(scope='spacing') — 사내 통일 띄어쓰기 표기는 분리/통일
                    #   제안에서 제외(설계 E ⑦, 예: '매출액' 붙여쓰기). 빈 스냅샷이면 무영향.
                    try:
                        from core import userdict as _ud
                        _ud_sp_exc = _ud.exception_set("spacing")
                    except Exception:
                        _ud_sp_exc = frozenset()
                    # AI가 이미 다룬 어절은 제외(중복 카드 방지). ⚠ **방향이 중요**:
                    #   `clean in cov`(어절이 더 긴 AI 교정 구간의 부분)일 때만 스킵한다.
                    #   반대 방향 `cov in clean`(AI 단어가 어절의 부분)은 쓰지 않는다 —
                    #   한 글자 런('는')이나 접두 일치('리플렛'⊂'리플렛등', norm '리플렛→리플릿'
                    #   때문에 covered에 듦)가 **별개의 띄어쓰기 교정을 통째로 삼키는** 과억제를
                    #   냈다(실측: '하는생각으로'·'리플렛등' 미탐). 띄어쓰기는 글자를 안 바꾸므로
                    #   접두가 겹쳐도 별도 카드로 두는 게 맞다.
                    covered = set()
                    for c in merged:
                        if c.source == "ai_polish":
                            continue
                        covered.update(re.findall(r"[가-힣]+", c.original))
                    for eojeol, spaced in _morph.find_spacing_suggestions(text):
                        if eojeol in existing:
                            continue
                        clean = re.sub(r"[^가-힣]", "", eojeol)
                        if any(clean in cov for cov in covered):  # 어절⊆AI구간만 스킵
                            continue
                        # 사내 통일 띄어쓰기 예외 → 분리 제안 억제(설계 E ⑦)
                        if _ud_sp_exc and (clean in _ud_sp_exc
                                           or _strip_josa(eojeol) in _ud_sp_exc):
                            continue
                        # 정상 복합어(사전 등재어)면 분리 제안하지 않음 — 노이즈 억제
                        if _dict_ok:
                            base = _strip_josa(eojeol)
                            if (_nd.lookup_word(clean)["exists"]
                                    or (base and _nd.lookup_word(base)["exists"])):
                                continue
                        sp_cards.append(Correction(
                            original=eojeol, corrected=spaced,
                            reason="[검수] 띄어쓰기 교정 → 사용자 검토 필요\n— 형태소 분석에 의한 띄어쓰기 제안",
                            source="spacing", color=HL_TYPO,
                            category="띄어쓰기", confidence="low",
                        ))
                        existing.add(eojeol)

                    # 체언+엄선 의존명사(등/말 등) — '리플릿등'→'리플릿 등', '9월말'→'9월 말'.
                    #   ⚠ 위 '복합어 사전 등재 가드'를 적용하지 않는다. clean에서 숫자를
                    #   떼면 '월말'·'월초'가 등재어로 잡혀 정작 '9월 말'을 못 띄우기 때문.
                    #   화이트리스트(_ENUM_DEP/_TIME_DEP) + 꼬리 경계 검사가 자체 검증이다.
                    for eojeol, spaced in _morph.find_dependent_noun_spacing(text):
                        if eojeol in existing:
                            continue
                        clean = re.sub(r"[^가-힣]", "", eojeol)
                        if any(clean in cov for cov in covered):  # 어절⊆AI구간만 스킵(위 [7] 주석)
                            continue
                        # '차등'(差等)·'고등'처럼 **전체가 등재 표제어**인데 kiwi가 '차+등(의존명사)'
                        #   으로 과분해한 경우는 띄우지 않는다('차등'→'차 등' 오교정, 사용자 보고).
                        #   ⚠ 숫자 포함('9월말')엔 dict 가드를 적용 안 함 — clean에서 숫자를 떼면
                        #   '월말'이 등재어라 정작 '9월 말'을 막는다(화이트리스트+꼬리경계가 자체 검증).
                        if (_dict_ok and not re.search(r"\d", eojeol)
                                and _nd.lookup_word(clean)["exists"]):
                            continue
                        if _ud_sp_exc and (clean in _ud_sp_exc
                                           or _strip_josa(eojeol) in _ud_sp_exc):
                            continue
                        sp_cards.append(Correction(
                            original=eojeol, corrected=spaced,
                            reason="[검수] 의존명사 띄어쓰기 → 사용자 검토 필요\n— 체언 뒤 '등·말' 등은 띄어 씀",
                            source="spacing", color=HL_TYPO,
                            category="띄어쓰기", confidence="low",
                        ))
                        existing.add(eojeol)

                    # 닫는 기호 뒤 체언 띄어쓰기 — '‘표준’규칙'→'‘표준’ 규칙', '(센터)운영'→
                    #   '(센터) 운영'. 기호 뒤 조사/용언은 후보 아님(붙임 유지). (주)·(1) 약어 제외.
                    for eojeol, spaced in _morph.find_symbol_noun_spacing(text):
                        if eojeol in existing:
                            continue
                        clean = re.sub(r"[^가-힣]", "", eojeol)
                        if any(clean in cov for cov in covered):
                            continue
                        sp_cards.append(Correction(
                            original=eojeol, corrected=spaced,
                            reason="[검수] 기호 뒤 띄어쓰기 → 사용자 검토 필요\n— 닫는 기호 뒤 명사는 띄어 씀",
                            source="spacing", color=HL_TYPO,
                            category="띄어쓰기", confidence="low",
                        ))
                        existing.add(eojeol)

                    # 보조용언 '-어야 하다/되다' 띄어쓰기 — '···해야한다'→'···해야 한다'.
                    #   AI가 청크별로 한 곳은 잡고 다른 곳은 놓치는 일관성 미탐(사용자 보고:
                    #   협력해야한다 교정·고려해야한다 미탐)을 결정론 백스톱으로 전 등장 일관 처리.
                    #   kiwi 형태소 경계라 공백 위치가 확정(글자 불변·환각 0)이고, 한글 맞춤법
                    #   제47항상 '-어야'는 붙여쓰기 미허용이라 문법상 확정적 → **high(자동 적용)**.
                    #   (사용자 결정: AI가 잡은 협력해야한다처럼 두 모드 모두 일관되게 적용)
                    for eojeol, spaced in _morph.find_auxiliary_verb_spacing(text):
                        if eojeol in existing:
                            continue
                        clean = re.sub(r"[^가-힣]", "", eojeol)
                        # ⚠ 정확 일치만 스킵(부분문자열 금지). 보조용언 어절('해야한다')은
                        #   더 긴 AI 교정어('협력해야한다')의 부분문자열이라, 과거 부분문자열
                        #   스킵(any clean in cov)은 '재정의 해야한다'·'있도록 해야한다'의
                        #   standalone '해야한다' 카드를 통째로 잘못 억제했다(사용자 보고 미탐).
                        if clean in covered:
                            continue
                        # 분석 확신도 — 근접 대안 읽기(core.doc_analysis.TIE_DELTA)에서 그 자리가
                        #   '-어야 + 하/되' 경계로 읽히지 않으면 자동 적용하지 않고 검수로 내린다.
                        tie = _morph.aux_verb_spacing_near_tie(text, eojeol, spaced)
                        sp_cards.append(Correction(
                            original=eojeol, corrected=spaced,
                            reason=("[검수] 보조용언 띄어쓰기 → 사용자 검토 필요\n— '···해야 한다/된다'는"
                                    " 띄어 씀이 원칙 · 형태소 분석이 갈리는 자리" if tie else
                                    "보조용언 띄어쓰기\n— '···해야 한다/된다'는 띄어 씀이 원칙"),
                            source="spacing", color=HL_TYPO,
                            category="띄어쓰기", confidence="low" if tie else "high",
                        ))
                        existing.add(eojeol)

                    # 본용언 '-아/-어' + 보조용언(주/보/나가 등) 띄어쓰기 — '보상해주는'→
                    #   '보상해 주는'. 제47항상 띄어 씀이 원칙이나 붙여 씀도 허용 → **저신뢰
                    #   검수 카드**(자동수정 아님). '-어지다' 피동·'예뻐하다'의 '하'는 화이트
                    #   리스트에서 빠져 분리 안 됨(실문서 거짓양성 0 확인).
                    for eojeol, spaced in _morph.find_aux_connective_spacing(text):
                        if eojeol in existing:
                            continue
                        clean = re.sub(r"[^가-힣]", "", eojeol)
                        if clean in covered:  # 정확 일치만 스킵(부분문자열 금지 — 위 [7] 주석)
                            continue
                        sp_cards.append(Correction(
                            original=eojeol, corrected=spaced,
                            reason="[검수] 보조용언 띄어쓰기 → 사용자 결정 필요\n— 띄어 씀이 원칙이나, 붙임도 허용",
                            source="spacing", color=HL_TYPO,
                            category="띄어쓰기", confidence="low",
                        ))
                        existing.add(eojeol)

                    # 피동 '-어지다' 붙여쓰기 — '이루어 졌다'→'이루어졌다'(한 단어). AI가 같은
                    #   문서에서 '이루어 졌다'는 붙이고 '이루어 졌고'는 놓치는 비결정성을 결정론
                    #   백스톱으로 전 등장 일관 붙임. '-아/-어 + 피동 지'로 좁혀 거짓양성 0(실문서
                    #   검증). 문법상 한 단어라 **high(자동 적용)**. original이 '이루어 졌고'(공백
                    #   포함)라 dedup은 그 전체 문자열로 본다(clean은 공백 무시라 부적합).
                    for orig, joined in _morph.find_eojida_join(text):
                        if orig in existing:
                            continue
                        # 분석 확신도 — 붙인 문자열의 근접 대안 읽기 중 피동 '-어지다'가 아닌 것이
                        #   있으면('고려하여질적'처럼 체언이 숨는 부류) 자동 적용하지 않고 검수로 내린다.
                        tie = _morph.eojida_join_near_tie(orig)
                        sp_cards.append(Correction(
                            original=orig, corrected=joined,
                            reason=("[검수] 피동 '-어지다' 붙여쓰기 → 사용자 검토 필요\n— 한 단어이므로"
                                    " 붙여 씀(예: 이루어지다) · 형태소 분석이 갈리는 자리" if tie else
                                    "피동 '-어지다'는 한 단어이므로 붙여 씀(예: 이루어지다)"),
                            source="spacing", color=HL_TYPO,
                            category="띄어쓰기", confidence="low" if tie else "high",
                        ))
                        existing.add(orig)

                    # 띄어 쓴 조사 붙이기 — '스타트업 뿐 아니라'→'스타트업뿐 아니라', '가지기 보다는'→
                    #   '가지기보다는', '수 밖에'→'수밖에'. 조사가 아니라 **왼쪽 말의 범주**를 문맥에서 읽어
                    #   판정한다(체언·명사형 뒤 = 조사 붙임 / 관형형 뒤 = 의존명사 띄움 — morph 주석).
                    #   문법상 확정이라 high. 부사로도 읽히는 꼬리 없는 '보다'·'마저'와 분석이 갈리는
                    #   자리는 검수(low). AI가 이미 이 구간을 고쳤으면 스킵(원문 포함 관계).
                    _jj_cov = [c.original for c in merged if c.source != "ai_polish" and c.original]
                    for orig, joined in _morph.find_josa_join(text):
                        if orig in existing or any(orig in co for co in _jj_cov):
                            continue
                        review = _morph.josa_join_needs_review(text, orig)
                        sp_cards.append(Correction(
                            original=orig, corrected=joined,
                            reason=("[검수] 조사 붙여쓰기 → 사용자 검토 필요\n— 조사면 앞말에 붙이고,"
                                    " 부사('보다'=더욱)나 의존명사로 쓰였으면 그대로 둡니다" if review else
                                    "조사는 앞말에 붙여 씀\n— 체언·명사형 뒤 '뿐·까지·보다' 등은 조사"),
                            source="spacing", color=HL_TYPO,
                            category="띄어쓰기", confidence="low" if review else "high",
                        ))
                        existing.add(orig)

                    # 복합명사 띄어쓰기 일관성 — 실무 교정 관행: 복합명사는 옳고 그름을
                    #   따지기보다 저자가 더 자주 쓴 표기로 통일한다(예: '정책보고서'(다수)와
                    #   '정책 보고서'(소수) 혼재 → 소수형을 다수형으로). 복합명사 '분리'는 위
                    #   POS 백스톱에서 제외했고, 여기선 혼재만 다수결로 정리한다.
                    # 동률(1:1 등)도 검수 카드로 표출(사용자 정책 결정 2026-07-02) — 방향은
                    #   사전 기반 규범 기본값(등재 복합어=붙임 / 미등재=띄어쓰기 원칙).
                    _cons_exists = (lambda w: _nd.lookup_word(w)["exists"]) if _dict_ok else None
                    # ⚠ 이 카드만은 **공백을 지운 clean으로 AI 중복 판정을 하면 안 된다.**
                    #   쟁점이 띄어쓰기 자체라 '개인 정보'와 '개인정보'의 clean이 같아지고,
                    #   covered는 한글 '런'이라 공백이 없다 → AI가 **이미 붙어 있는** 다른
                    #   등장('개인정보에 …'의 조사 교정)을 건드리기만 해도 문서 전체 통일
                    #   카드가 통째로 사라졌다(사용자 보고 2026-07-31). 게다가 방향도 거꾸로였다:
                    #   AI가 **소수형(띄어쓴 형태)** 을 실제로 고친 경우엔 런이 '개인'·'정보'로
                    #   쪼개져 오히려 스킵되지 않았다. → 소수형 문자열을 AI 교정 원문에서
                    #   **그대로** 찾아 실제로 겹칠 때만 스킵한다.
                    # ⚠ 사전 안전망 카드(dict_flag)는 '이미 다룬 표기'로 세지 않는다 — 글자를 바꾸지 않는
                    #   '확인 권장' 카드라 문서 전체 통일을 막을 이유가 없다. 예전엔 미등재어 카드
                    #   '글로벌인재'가 31:1 일관성 카드를 막아 자동 통일이 사라지고 이음매 계층의 검수
                    #   카드만 남았다(2026-10-19 — [6] 덮임 판정을 바로잡아 안전망 카드가 더 드러나며 확인).
                    #   같은 원문의 일관성 카드가 생기면 그 안전망 카드는 [9.2] 뒤 _drop_flags_under_consistency가
                    #   뺀다(낱말은 이미 보인다 — 일관성 카드를 만드는 [9.2]까지 끝나야 판정할 수 있다).
                    _flag_only = ({c.original for c in merged if c.source == "dict_flag"}
                                  - {c.original for c in merged if c.source != "dict_flag"}
                                  - {c.original for c in sp_cards})
                    _ai_origs = [c.original for c in merged
                                 if c.source not in ("ai_polish", "dict_flag") and c.original]
                    from core import consistency_family as _cf
                    # 인용 구간(남의 제목·참고문헌)은 다수결 표를 던지지 않는다 — 가린 텍스트로 센다.
                    #   그 속 등장은 검수 패널이 excluded로 둔다(core/citation_spans 헤더).
                    from core import citation_spans as _cit
                    for minority, majority, n_min, n_maj, basis in \
                            _morph.find_compound_spacing_consistency(
                                _cit.mask(text), exists_fn=_cons_exists, with_basis=True):
                        if minority in existing and minority not in _flag_only:
                            continue
                        clean = re.sub(r"[^가-힣]", "", minority)
                        # AI가 이 표기의 **모든 등장**을 이미 다뤘을 때만 스킵한다.
                        #   일부만 건드린 경우(실측: 2곳 중 1곳 — AI가 인용된 뉴스 제목
                        #   한 줄을 손봤을 뿐)에도 스킵하면, 남은 등장은 아무 카드도 못 받고
                        #   **문서 전체 통일이라는 이 카드의 본래 일**도 함께 사라진다.
                        _n_doc = text.count(minority)
                        _n_ai = sum(o.count(minority) for o in _ai_origs)
                        if _n_doc and _n_ai >= _n_doc:
                            continue
                        # 사내 통일 띄어쓰기 예외 → 다수표기 통일 제안에서도 제외(설계 E ⑦)
                        if _ud_sp_exc and clean in _ud_sp_exc:
                            continue
                        # 다수 표기가 명확하면 high(자동 적용), 근소한 차이·동률은 low(검토).
                        tie = (n_min == n_maj)
                        close = tie or (n_maj - n_min <= 1 and n_min >= 2)
                        conf = "low" if close else "high"
                        if tie:
                            reason = (f"[검수] 띄어쓰기 일관성 → 사용자 결정 필요\n"
                                      f"— {majority}({n_maj}) : {minority}({n_min})")
                            # 동률 방향을 겹치는 낱말의 이음매로 정했으면 그 근거를 보인다 —
                            #   가족·규범 기본값과 방향이 다를 수 있어 사용자가 이유를 알아야 한다.
                            if basis and basis[0] == "nested":
                                _w = " · ".join(
                                    f"{w}(붙임 {a})" if a else f"{w}(띄움 {b})"
                                    for w, a, b in basis[1][:3])
                                reason += f"\n— 겹치는 낱말 표기에 맞춤: {_w}"
                        else:
                            tag = "[검수] " if close else ""
                            reason = (f"{tag}띄어쓰기 일관성 → 다수 표기로 통일\n"
                                      f"— {majority}({n_maj}) : {minority}({n_min})")
                        sp_cards.append(Correction(
                            original=minority, corrected=majority,
                            reason=reason,
                            source="spacing", color=HL_TYPO,
                            category="띄어쓰기", confidence=conf,
                            # 통일 방향은 편집 선택 — 검수 패널이 '반대 표기로
                            #   통일'(다수→소수 역방향) 액션을 제공할 수 있게 표시.
                            consistency_flip=True,
                            # 가족(머리낱말) 정합 근거 — '표기 일관성 제안' 단계가 쓴다.
                            #   소수/다수 축 → 붙임/띄어쓴 축 변환은 단일 출처에 맡긴다.
                            spacing_family=_cf.evidence_of(
                                minority, majority, n_min, n_maj),
                        ))
                        existing.add(minority)
                    # (복합명사 일관성 건수는 아래 '띄어쓰기 백스톱' 합계에 포함)

                # 부호·영문 띄어쓰기(규칙 기반) — kiwi가 못 잡는 문장부호/스크립트
                #   경계(예: 'life.Let's'→'life. Let's', '가"Say'→'가 "Say'). 보수적
                #   규칙 + 약어·소수점·URL 예외. 한글 불필요(영문 구간 포함) → 별도 수집.
                try:
                    from core import spacing_rules as _sr
                    for orig, fixed in _sr.find_punct_spacing(text):
                        if orig in existing:
                            continue
                        sp_cards.append(Correction(
                            original=orig, corrected=fixed,
                            reason="[검수] 문장부호 · 영문 띄어쓰기 → 사용자 검토 필요\n— 문장부호와 영문 등의 띄어쓰기 누락 의심",
                            source="spacing", color=HL_TYPO,
                            category="띄어쓰기", confidence="low",
                        ))
                        existing.add(orig)
                    # 인용부호 띄어쓰기 정규화 — 여는따옴표 앞 띄움 + 닫는따옴표 뒤 조사 붙임
                    #   (국립국어원'맞춤법규칙' 에 → 국립국어원 '맞춤법규칙'에). 공백만 가감(환각 0).
                    for orig, fixed in _sr.find_quote_spacing(text):
                        if orig in existing:
                            continue
                        sp_cards.append(Correction(
                            original=orig, corrected=fixed,
                            reason="[검수] 인용부호 띄어쓰기 → 사용자 검토 필요\n— 여는따옴표 앞 띄움 / 조사 붙임 제안",
                            source="spacing", color=HL_TYPO,
                            category="띄어쓰기", confidence="low",
                        ))
                        existing.add(orig)
                    # 문장부호↔여는 따옴표 띄어쓰기 — 부호 뒤 여는 따옴표 띄움 + 여는
                    #   따옴표 뒤 공백 제거("있다.'천인계획'"→"있다. '천인계획'",
                    #   ',“ Artificial'→', “Artificial' — 미탐 보고 2026-07-03). 공백만 가감.
                    from core import quote_rules as _qr
                    for orig, fixed in _qr.find_quote_punct_spacing(text):
                        if orig in existing:
                            continue
                        sp_cards.append(Correction(
                            original=orig, corrected=fixed,
                            reason="[검수] 부호 · 따옴표 띄어쓰기 → 사용자 검토 필요\n— 문장부호 뒤 여는 따옴표는"
                                   " 띄고, 여는 따옴표는 뒤 내용에 붙임",
                            source="spacing", color=HL_TYPO,
                            category="띄어쓰기", confidence="low",
                        ))
                        existing.add(orig)
                    # 종결어미 뒤 인용·보충 괄호 붙임 — '있다 (경향신문'→'있다(경향신문'
                    #   (괄호는 앞말에 붙여 씀 — 미탐 보고 2026-07-03). kiwi EF 가드로
                    #   표 머리 'A기업 (…)'류 체언+괄호 간격은 건드리지 않음. 공백만 제거.
                    from core import bracket_rules as _br_at
                    for orig, fixed in _br_at.find_paren_attach(text):
                        if orig in existing:
                            continue
                        sp_cards.append(Correction(
                            original=orig, corrected=fixed,
                            reason="[검수] 괄호 붙임 → 사용자 검토 필요\n— 인용 · 보충 괄호는 앞말에 붙여 씀",
                            source="spacing", color=HL_TYPO,
                            category="띄어쓰기", confidence="low",
                        ))
                        existing.add(orig)
                    # 숫자 단위 띄어쓰기 — '13.6억원'→'13.6억 원', '10만명'→'10만 명',
                    #   '5만달러'→'5만 달러'(큰수단위 뒤 통화·수량·계량 단위).
                    #   AI가 청크별로 일부만 잡는 유형이라 결정론으로 모든 등장 보강.
                    #   ⚠ 위 형태소 백스톱은 이 부류를 **구조적으로 못 낸다** — 워커 사전
                    #   가드의 lookup_word()가 숫자를 떼고 조회해 '10만원'→'만원'(滿員),
                    #   '10만명'→'만명'을 등재어로 보고 카드를 죽인다. 수량 표기는 사전
                    #   가드가 없는 이 결정론 경로가 책임진다(2026-07-28 실측).
                    #   ⚠ AI가 이미 다룬 어절과 겹치면 스킵(원문 substring 대조 — '12,9억원'류).
                    _ai_orig = [c.original for c in merged if c.original]
                    for orig, fixed in _sr.find_unit_spacing(text):
                        if orig in existing:
                            continue
                        if any(co in orig or orig in co for co in _ai_orig):
                            continue
                        sp_cards.append(Correction(
                            original=orig, corrected=fixed,
                            reason="[검수] 숫자 단위 띄어쓰기 → 단위 명사는 띄어 씀",
                            source="spacing", color=HL_TYPO,
                            category="띄어쓰기", confidence="low",
                        ))
                        existing.add(orig)
                except Exception as e:
                    log(f"  [띄어쓰기] 부호 규칙 스킵: {e}")
                if sp_cards:
                    merged.extend(sp_cards)
                    # 띄어쓰기 카드는 신뢰도가 섞여 있다(저신뢰 검수 백스톱 +
                    #   high 자동 적용: 보조용언 '해야 한다', 다수표기 통일). 요약 로그
                    #   버킷을 신뢰도로 갈라 '자동 적용/검토 필요'를 정확히 집계한다.
                    n_auto_sp = sum(1 for c in sp_cards if c.confidence != "low")
                    n_rev_sp = len(sp_cards) - n_auto_sp
                    if n_auto_sp:
                        det_auto.append(("띄어쓰기", n_auto_sp))
                    if n_rev_sp:
                        det_review.append(("띄어쓰기", n_rev_sp))
            except Exception as e:
                log(f"  [띄어쓰기] 백스톱 스킵: {e}")

        self._emit_pct(91, "실단어 오타 탐지 중…")
        # [7.5] 실단어 오류 검수 카드 — 오타가 **사전 등재어**에 떨어져 사전 스크리닝이
        #     원리적으로 못 보는 부류('부고 있다'→'보고 있다', '확용하는'→'활용하는').
        #     kiwi 언어모델의 문맥 점수로 후보를 만들고(core/realword.py) **AI가 1회
        #     호출로 판정**해 통과한 것만 저신뢰 카드로 낸다.
        #
        #     ⚠ 두 단계 모두 필수다. 검증을 빼면 정밀도가 95%→36%로 무너져 카드가
        #       노이즈가 된다(실측 2026-07-28, 실파일 12건·178만자). 그래서 엔진이
        #       없거나(use_ai=False·키 없음) 검증이 실패하면 **후보를 통째로 버린다**.
        #     ⚠ confidence는 **항상 low**다. 이 값을 올리는 순간 이 기능은 저장소가
        #       영구 금지한 '거리 기반 추측 치환'(BK-tree·consistency Case B)이 된다
        #       — core/realword.py 헤더의 금지선 참조. 절대 high로 올리지 말 것.
        #     실측 효과: 문서당 카드 1.6건·정밀도 95%. 현행 전체 경로(사전+AI)를 통과해
        #       교정본에까지 살아남은 오타 5건을 이 경로가 잡았다.
        if (engine is not None and merged is not None
                and not self._stop.is_set()
                and hasattr(engine, "verify_realword")):
            try:
                from core import realword as _rw
                if not _rw.available():
                    log("  [실단어] 형태소 분석 비활성 — 스킵")
                else:
                    self.step_changed.emit("analyze", "실단어 오타 탐지 중…")
                    cands = _rw.find_candidates(text, stop_event=self._stop, logger=log)
                    # 이미 다른 레이어가 손댄 어절 — 같은 자리에 카드가 두 장 생기면 적용 단계에서
                    #   등장 인덱스가 어긋난다([8] 참조). 그래서 **카드를 더하지 않는다.** 다만 예전처럼
                    #   검증 전에 통째로 버리지도 않는다 — 그 어절을 차지한 카드가 이 finder와 다른 답을
                    #   냈다면 finder의 방향이 그 자리의 유일한 반대 의견이다(2026-10-23 코퍼스: 20원고에서
                    #   '확인 권장'만 있던 '대응학'(→대응할)·'테스크포스'(→태스크포스), AI가 '영유아'로 고친
                    #   '아동의 영육 형태'(→양육)가 검증 전에 사라졌다). 검증을 통과하면:
                    #     ① 방향 없는 카드(안전망 dict_flag · 글자를 안 바꾸는 띄어쓰기 카드)가 그 어절 하나만
                    #        다룬 자리 → 그 카드를 실단어 카드로 **바꿔 끼운다**(같은 원문 카드는 계속 한 장).
                    #     ② AI 카드가 다른 방향으로 고친 자리 → AI 카드를 검수(low)로 내리고 사유에 다른 후보를
                    #        적는다(지우지 않는다 — 어느 쪽이 맞는지는 사람이 본다).
                    #   그 밖의 카드(사전·규범 결정론, 일관성·이음매 묶음)가 차지한 어절은 예전처럼 제외한다.
                    #   ⚠ 어느 경로든 실단어 불변식(low · 검수 전용 · AI 검증 필수)은 그대로다.
                    owners = {}
                    for c in merged:
                        if c.source == "ai_polish":
                            continue
                        for run in dict.fromkeys(re.findall(r"[가-힣]+", c.original)):
                            owners.setdefault(run, []).append(c)

                    def _directionless(c, word):
                        if re.findall(r"[가-힣]+", c.original) != [word]:
                            return False
                        return c.source == "dict_flag" or (
                            c.source == "spacing" and not c.consistency_flip
                            and not c.junction_group)

                    # 같은 방향을 이미 낸 카드가 있는 낱말은 다른 후보를 보지 않는다('위료비'의 2등 '연료비').
                    agreed = {r["original"] for r in cands
                              if any(r["corrected"] in c.corrected
                                     for c in owners.get(r["original"], ()))}
                    kept = []
                    for r in cands:
                        own = owners.get(r["original"])
                        if not own:
                            kept.append(r)
                        elif r["original"] not in agreed and all(
                                _directionless(c, r["original"]) or c.source == "ai_typo"
                                for c in own):
                            kept.append(r)
                    cands = kept
                    if cands:
                        log(f"  [실단어] 후보 {len(cands)}건 — AI 검증 요청")
                        ok = engine.verify_realword(cands, logger=log,
                                                    stop_event=self._stop)
                        rw_cards = []
                        seen_rw = set()
                        replaced, demoted = [], []
                        for r in ok:
                            if r["original"] in seen_rw:
                                continue
                            seen_rw.add(r["original"])
                            own = owners.get(r["original"], [])
                            ai_own = [c for c in own if c.source == "ai_typo"]
                            if ai_own:
                                # 같은 문맥에서 finder 교정이 AI 교정보다 뚜렷이 자연스러울 때만 내린다 —
                                #   finder는 같은 길이 치환만 만들어, 정답이 글자 수가 다른 AI 교정
                                #   ('대응학'→'대응하기')을 길이 맞는 오답('대응할')으로 끌어내릴 수 있다.
                                for c in ai_own:
                                    if not _rw.outscores(text, r["original"], r["corrected"],
                                                         c.original, c.corrected):
                                        continue
                                    why = (c.reason or "").strip()
                                    c.reason = (("" if why.startswith("[검수]") else "[검수] ")
                                                + why + f"\n— 문맥 검증의 다른 후보: "
                                                f"'{r['original']}'→'{r['corrected']}'")
                                    c.confidence = "low"
                                    demoted.append(c)
                                continue
                            if own:
                                replaced.extend(own)
                            rw_cards.append(Correction(
                                original=r["original"], corrected=r["corrected"],
                                reason="[검수] 문맥상 어색한 낱말 — 오타 의심(검토 필요)",
                                source="realword", color=HL_TYPO,
                                category="맞춤법",
                                confidence="low",   # ⚠ 고정. 위 금지선 참조.
                            ))
                        if replaced:
                            _gone = {id(c) for c in replaced}
                            merged[:] = [c for c in merged if id(c) not in _gone]
                            log(f"  [실단어] 방향 없는 카드 {len(replaced)}건 → 실단어 카드로 대체")
                            for c in replaced:
                                log(f"      · {c.source} '{c.original}'")
                        if demoted:
                            log(f"  [실단어] 다른 카드와 방향이 갈린 자리 {len(demoted)}건 — 검수로 내림")
                            for c in demoted:
                                log(f"      · '{c.original}'→'{c.corrected}'")
                        if rw_cards:
                            merged.extend(rw_cards)
                            det_review.append(("실단어 오타", len(rw_cards)))
                            log(f"  → 실단어 오타 검수 카드 {len(rw_cards)}건 추가")
                    else:
                        log("  [실단어] 후보 없음")
            except Exception as e:
                log(f"  [실단어] 탐지 스킵: {e}")

        self._emit_pct(93, "적용 정합성 정리 중…")
        # [8] 적용 정합성 — 접두 부분문자열로 이미 처리되는 조사 변형 교정 제거.
        #     bare형('뱃지'→'배지')과 조사형('뱃지를'→'배지를')이 공존하면 적용 단계에서
        #     등장 인덱스가 어긋나 '수락 등장 미적용·거절 등장 오적용' 버그가 난다
        #     (부분 거절 시 특히). 조사형은 bare형의 부분문자열 치환으로 동일 결과가
        #     나오므로 안전하게 제거해 단일 교정으로 통일한다(검수 패널 등장 집합 ↔
        #     브리지 RepeatFind 집합 일치 → 부분 거절까지 정확히 동작).
        if merged:
            try:
                from core.consistency_pass import drop_redundant_josa_variants
                merged = drop_redundant_josa_variants(merged, logger=log)
            except Exception as e:
                log(f"  [적용 정합성] 조사 변형 정리 스킵: {e}")

        self._emit_pct(94, "겹치는 교정 합성 중…")
        # [9] 겹치는 교정 합성 — 같은 구간에 '철자(규범표기/맞춤법) 교정'과 '띄어쓰기/문장부호
        #     교정'이 공존하면 띄어쓰기 카드에 철자 교정을 합성해 **한 카드로** 보여준다.
        #     예) '리플렛등→리플렛 등'(띄어쓰기·low) + '리플렛→리플릿'(규범표기·high)
        #        ⇒ '리플렛등→리플릿 등' 한 카드. 철자 카드는 다른 위치 단독 등장용으로 보존하며,
        #        적용은 '긴 원문 우선 정렬'(hwp_bridge_worker)+consumed 재분류로 이중치환 없이 정합.
        if merged:
            try:
                word_fixes = {}      # {오타/비표준 표기: 표준 표기} — 공백 없는 단어 단위 고신뢰
                for c in merged:
                    if (c.source == "dict" and c.confidence == "high"
                            and c.category in ("규범표기", "맞춤법", "표준어", "외래어")
                            and " " not in c.original and len(c.original) >= 2
                            and c.original != c.corrected):
                        word_fixes[c.original] = c.corrected
                n_compose = 0
                if word_fixes:
                    for c in merged:
                        if c.source not in ("spacing", "punct"):
                            continue
                        new_corr, applied = c.corrected, []
                        for orig, corr in word_fixes.items():
                            # 철자 오타가 이 카드의 원문·교정문 양쪽에 온전히 들어 있을 때만 합성
                            if orig in c.original and orig in new_corr:
                                composed = new_corr.replace(orig, corr)
                                if composed != new_corr:
                                    new_corr = composed
                                    applied.append((orig, corr))
                        if applied and new_corr != c.corrected:
                            tag = ", ".join(f"{o}→{n}" for o, n in applied)
                            c.corrected = new_corr
                            c.reason = (c.reason + f" + 규범표기 합성({tag})").strip()
                            n_compose += 1
                if n_compose:
                    log(f"  → 교정 합성: 철자+띄어쓰기/부호 겹침 {n_compose}건을 한 카드로 통합")
            except Exception as e:
                log(f"  [합성] 겹치는 교정 합성 스킵: {e}")

        self._emit_pct(95, "이음매 정합 검사 중…")
        # [9.2] 이음매(junction) 정합 — 중첩 낱말이 같은 띄어쓰기 이음매를 서로 반대로
        #     결정하는 문제를 정리한다(사용자 보고 2026-07-30). '수당수급자'→'수당 수급자'와
        #     '수당수급자확인서'→'수당수급자 확인서'가 각각 정당해 보이지만 함께 수락하면
        #     같은 이음매가 문서에서 갈린다. 실측(보고서 4종): 충돌 22쌍 중 **20쌍이
        #     자동적용 카드 관여** — 사용자가 카드조차 보지 못한 채 표기가 갈렸다.
        #     계층은 '낱말 자체 근거 > 이음매 근거 > 규범 기본값'이며, 양쪽 낱말 근거가
        #     다 명확하면 **정당한 구분**으로 보존한다('출산 전후' vs '출산전후휴가').
        #     상세 근거·불변식은 core/junction_pass.py 헤더.
        #     ⚠ [9] 뒤에 둔다 — 철자 합성으로 글자가 바뀐 카드는 이 패스 대상이 아니다
        #     (글자 불변만 다룸). ⚠ [9.5] **앞**에 둔다 — 미탐 보완으로 새로 만든 카드도
        #     문서 대조 검증을 받아야 한다.
        if merged and not self._stop.is_set():
            try:
                from core import junction_pass as _jp
                try:
                    from core import userdict as _ud2
                    _jp_exc = _ud2.exception_set("spacing")
                except Exception:
                    _jp_exc = frozenset()
                # 사전 등재 검사 — 근소차·동률 미탐 보완(세 조각 이상)의 규범 기본값용([7] 동률과 같은 값).
                _jp_exists = None
                if validator and validator.available:
                    import nikl_dict as _nd_jp
                    _jp_exists = lambda w: _nd_jp.lookup_word(w)["exists"]   # noqa: E731
                # 변이표도 [7]과 같은 가린 텍스트로 센다 — 인용 구간은 저자 표기의 증거가 아니다.
                from core import citation_spans as _cit
                jd = _jp.resolve(merged, _cit.mask(text), logger=log, exception_set=_jp_exc,
                                 exists_fn=_jp_exists)
                # 화면에는 **한 줄로만** 낸다(사용자 지정 2026-07-30). 개별 판정
                #   (미탐 보완/방향 정정/규칙 카드 검수 강등/이음매 정합/정합 보류/이음매 그룹/
                #   상호 무효화 쌍)은 위
                #   resolve가 `· ` 불릿 상세로 원문 로그에 남기고 activity_panel._ITEM_RE가
                #   표시에서 걸러낸다 — 진단은 보존하고 화면만 정리하는 표준 방식이다.
                #   n = 실제로 카드를 만들거나 고친 판정 수(보존은 무연산이라 제외).
                #   ⚠ jd["mutual"](상호 무효화 쌍)은 더하지 않는다 — 그 쌍은 예외 없이
                #     이음매 그룹으로 묶여 grouped에 이미 반영된다(더하면 이중 계상).
                n = (jd.get("recovered", 0) + jd.get("redirected", 0)
                     + jd.get("dropped", 0) + jd.get("harmonized", 0)
                     + jd.get("grouped", 0) + jd.get("demoted", 0))
                if n:
                    log(f"  [보완] 용어간 이음매 정합성 판정 {n}건 추가")
                # '정당한 구분 유지'는 카드를 만들지도 고치지도 않는 **보존** 판정이라
                #   위 n에 들어가지 않는다. 그렇다고 개별 라인만 흘리면 화면이 지저분해져
                #   같은 방식으로 한 줄에 접는다(사용자 지정 2026-07-31).
                if jd.get("preserved"):
                    log(f"  [보완] 정당한 구분 유지 {jd['preserved']}건 추가")
            except Exception as e:
                log(f"  [이음매 정합] 스킵: {e}")
            # 일관성 카드가 다 만들어졌다([7]·[9.2]) — 같은 원문의 안전망 카드를 뺀다(함수 주석).
            _gone = _drop_flags_under_consistency(merged)
            if _gone:
                det_review[:] = [(l, n - _gone) if l == "사전안전망" else (l, n)
                                 for l, n in det_review]

        # [9.5] 적용 가능성 검증 — '문서에서 찾을 수 있는 원문'만 카드로 내보낸다(불변식).
        #     실패 항목 근절(사용자 보고 2026-07-03 — 30.hwp 실패 33건 중 5건이 이 부류):
        #     (a) 추출 텍스트 대조 — AI가 원문을 재구성하며 줄나눔('필\n요'→'필 요')·
        #         가운뎃점('오픈소스·커뮤니티'→'오픈소스커뮤니티')을 정규화해 만든 **유령
        #         원문** 제거. 문서에 없는 원문은 적용이 100% 실패하고 미리보기 앵커도
        #         없어 카드 클릭 시 최상단으로 튄다.
        #     (b) 문서 실재 검증 — 추출 텍스트에는 있으나 문서에는 연속으로 존재하지 않는
        #         원문 제거('제시하였다.그러나' — 본문·각주 접합이나 책갈피·메모 앵커 등
        #         **보이지 않는 제어문자**가 원문 중간에 낌. GetText가 이를 삼켜 이어붙이나
        #         찾기/치환은 그 경계를 넘지 못함 — 실측 2026-07-03). 브리지 verify(RepeatFind,
        #         치환 없음·문서 무변경)로 걸러낸다. RepeatFind 도달 범위는 apply 1차 경로와
        #         동일(본문·표·글상자·각주 실측)이라 '검증 통과=적용 가능'이 성립한다.
        # (a-0) ★교정문에 개행이 든 교정 제거 — **문서 구조를 바꿔 버리는 유일한 경로**다.
        #   브리지 apply/verify는 매칭 직전에 `\n`을 **`\r`(문단 나눔)** 으로 바꾼다. 원문 쪽
        #   개행은 verify가 같은 변환으로 검증해 못 찾으면 자동 드롭되지만(아래 (b)),
        #   **교정문 쪽 개행은 아무도 검증하지 않아** InsertText가 문단 나눔을 문서에 심는다.
        #   ⚠ 특히 강제 줄 나눔 복원 이후로는 추출 텍스트의 개행이 늘어(162곳) AI가 이를
        #   교정문에 되돌려 담을 여지가 커졌다 — 실측 현재 0건이지만 구조적으로 무방비라
        #   막아 둔다(원본 문서를 훼손하는 종류의 실패는 사후 복구가 불가능하다).
        if merged and not self._stop.is_set():
            _nl = [c for c in merged if "\n" in (c.corrected or "")]
            if _nl:
                _nl_ids = {id(c) for c in _nl}
                merged = [c for c in merged if id(c) not in _nl_ids]
                log(f"  → 교정문에 줄바꿈이 든 교정 {len(_nl)}건 제외 "
                    "(적용 시 문서에 문단 나눔이 삽입돼 원고 구조가 바뀜)")

        if merged and not self._stop.is_set():
            ghosts = [c for c in merged
                      if c.original != c.corrected and c.original not in text]
            if ghosts:
                ghost_ids = {id(c) for c in ghosts}
                merged = [c for c in merged if id(c) not in ghost_ids]
                log(f"  → 본문 대조: 추출 원문과 불일치한 교정 {len(ghosts)}건 제외 "
                    "(AI가 원문 재구성 중 문자를 바꿈 — 적용 불가)")
                for g in ghosts[:5]:
                    log(f"      · '{g.original}' → '{g.corrected}'")
            to_check = sorted({c.original for c in merged if c.original != c.corrected})
            if to_check and not self._stop.is_set():
                self.step_changed.emit("validate", "문서 대조 검증 중…")
                self._emit_pct(96, f"문서 대조 검증 중… ({len(to_check)}건)")
                try:
                    verifier = HwpEditor(self.file_path, logger=log)
                    try:
                        verifier.open()
                        found = verifier.verify_originals(to_check)
                    finally:
                        try:
                            verifier.close()
                        except Exception:
                            pass
                    missing = {o for o, ok in found.items() if not ok}
                    if missing:
                        n_before = len(merged)
                        merged = [c for c in merged
                                  if c.original == c.corrected or c.original not in missing]
                        log(f"  → 문서 대조: 문서에서 연속으로 찾을 수 없는 교정 "
                            f"{n_before - len(merged)}건 제외 (원문 중간에 각주·책갈피 등 "
                            "보이지 않는 조판 문자 — 자동 치환 불가, 해당 위치 원문 확인 권장)")
                        # ⚠ **사유를 이름으로 남긴다.** 미검출은 '알 수 없는 실패'가 아니라
                        #   부류가 정해져 있는데, 원문만 찍으면 읽는 사람이 그걸 알 수 없다.
                        #   실측 감사(2026-08-07, 표본 어절 220·구 120 × 2파일): **미검출은
                        #   전부 자동 글머리표(∙)로 시작하는 원문 한 부류였다**. 글머리표는
                        #   문단 속성이라 GetText에는 글자로 나오지만 문서에는 글자가 없어
                        #   찾기가 닿지 못한다(실측: '∙비용분석' 불가 / '비용분석' 가능).
                        #   ⚠ 그렇다고 앞의 글머리표를 떼어 살리면 안 된다 — 떼는 순간
                        #     '변경'처럼 문서 곳곳에 있는 낱말이 되어 **엉뚱한 자리에**
                        #     적용된다(등장 수가 통째로 달라진다).
                        #   ⚠ 화면 로그 규약: 표시되는 줄은 `[태그]` + `n건`(개별 예시 금지).
                        n_bul = sum(1 for o in missing if o[:1] in _BULLET_HEADS)
                        if n_bul:
                            log(f"  [검증] 그중 자동 글머리표로 시작하는 원문 {n_bul}건 "
                                "· 글머리표는 글자가 아니라 문단 속성이라 찾기가 닿지 않음")
                        for o in sorted(missing)[:5]:
                            log(f"      · '{o}'")
                except Exception as e:
                    log(f"  [문서 대조] 검증 건너뜀: {e}")
                self._emit_pct(98, "문서 대조 검증 완료")

        # [9.6] 사전 안전망 재개방 — [6]에서 '다른 교정이 이미 다룸'(covered)으로 눌러 둔
        #     미등재어 중, **그 근거가 사라진** 것을 되살린다.
        #     [6]의 covered는 그 시점의 merged로 계산하는데, 그 뒤 [8](조사 변형 정리)과
        #     [9.5](본문·문서 대조)가 교정을 **드롭한다**. 근거가 드롭되면 그 낱말은
        #     AI 카드도 없고 사전 카드도 눌린 채라 **결과에서 통째로 증발**한다
        #     (실측: '재산관' 오타가 AI 켠 실행에서만 사라졌다 — [9.5]가 6건을 드롭한 뒤였다).
        #     ⚠ 이 패스는 [9.5] **뒤**여야 한다(드롭이 다 끝난 뒤의 covered를 봐야 함).
        #     되살린 카드는 original==corrected라 문서 대조 대상이 아니므로 순서상 안전하다.
        if held_flags and not self._stop.is_set():
            _covered_final = _flag_cover(merged)          # [6]과 같은 술어(_flag_cover 주석)
            _exist_orig = {c.original for c in merged}   # [7] 백스톱 등과 카드 중복 방지
            revived = [card for clean, card in held_flags
                       if not _covered_final(clean)
                       and card.original not in _exist_orig]
            if revived:
                merged.extend(revived)
                det_review.append(("사전안전망(재개방)", len(revived)))
                log(f"  → 안전망 재개방 {len(revived)}건 — AI 교정이 뒤에서 제외돼 "
                    f"근거가 사라진 미등재어를 검수 카드로 복구")

        # [9.7] 사용자 사전 보호 — **마지막 관문**. [4.6] 이후에도 결정론 패스가 계속
        #     카드를 만든다([5.6] 사내 페어 · [5.7] 규범표기 · [5.8] 어문 규범 · [6] 안전망 ·
        #     [7] 띄어쓰기 백스톱 · [7.5] 실단어 · [9.2] 이음매 · [9.6] 안전망 재개방).
        #     계층마다 검사를 심으면 새 계층이 생길 때마다 빠뜨린다 — 목록이 확정되는
        #     이 자리에서 한 번 훑는 편이 구조적으로 안전하다(판정식은 user_dict_file
        #     한 곳뿐이므로 두 번 부른다고 어긋나지 않는다).
        if udict is not None and merged and not self._stop.is_set():
            merged, _late = udict.filter_conflicts(merged, logger=log)

        # ⚠ **취소 재확인 — 부분 결과를 '정상 완료'로 내보내지 않는다.**
        #   [4]~[9.5]의 각 계층은 `self._stop`이 서면 개별적으로 **조용히 건너뛴다**.
        #   여기서 막지 않으면 사전 재검증([5])·문서 대조 검증([9.5])·이음매 정합([9.2])이
        #   통째로 빠진 목록이 완료 화면까지 올라가고, 취소했다는 표시도 남지 않는다.
        #   특히 위험한 조합 2가지:
        #     · `nikl_dict.validate`는 취소되면 **남은 항목을 재검증 없이 그대로 통과**시킨다
        #       → low로 강등됐어야 할 교정이 high로 남는다.
        #     · `auto_apply`면 그 high 교정이 검수 화면 없이 곧바로 문서에 적용된다.
        #   AI 직후(위 [3] 끝)에도 같은 검사가 있으나 그 뒤 구간엔 없었다(2026-07-31 감사).
        if self._stop.is_set():
            self.error.emit("사용자에 의해 취소되었습니다.")
            return

        # 검증 구간 종료 → 결과 집계 구간 시작(활동 로그 단계 경계 마커).
        log("[사전+결정론규칙 검증 완료]")
        log("[분석+검증 결과 정리 시작]")

        # 결정론 보강 패스 결과를 2줄로 요약(자동 적용 / 검토 필요) — 개별 라인 통합.
        if det_auto:
            tot = sum(c for _, c in det_auto)
            log("  → 사전·규칙 자동 교정 "
                + " · ".join(f"{l} {c}" for l, c in det_auto if c) + f" = {tot}건")
        if det_review:
            tot = sum(c for _, c in det_review)
            log("  → 검수 카드(검토 필요) "
                + " · ".join(f"{l} {c}" for l, c in det_review if c) + f" = {tot}건")

        self._emit_pct(100, "분석 완료")

        # JSON 직렬화
        corrections_json = [
            {
                "id":        i + 1,
                "original":  c.original,
                "corrected": c.corrected,
                "reason":    c.reason,
                "source":    c.source,
                "color":     c.color,
                "category":  c.category,
                "confidence": c.confidence,
                "consistency_flip": c.consistency_flip,   # 검수 패널 '반대 표기로 통일'
                "spacing_family": list(c.spacing_family),  # 검수 패널 '표기 일관성 제안' 가족 근거
                "junction_group": c.junction_group,       # 검수 패널 이음매 그룹 전파
                # ★사용자 사전 카드만 **수락 상태로** 검수 화면에 등장한다(사용자 지시
                #   2026-09-03) — 사용자가 직접 적어 낸 목록이라 다시 물을 이유가 없다.
                #   거절·직접수정은 그대로 가능하다(검수 패널의 일반 카드와 동일 경로).
                "status":    ("accepted" if c.source == user_dict_file.SOURCE
                              else "pending"),
            }
            for i, c in enumerate(merged)
        ]

        self.finished.emit(corrections_json)
