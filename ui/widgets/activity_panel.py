"""
ui/widgets/activity_panel.py — 우측 영구 활동 로그 패널
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
전 단계(추출→AI→적용)의 로그를 한 곳에 누적 표시한다. 분석→적용 사이에
클리어하지 않으므로 성공/실패 흐름을 한눈에 추적 가능.

⚠ **파이프라인 원문 로그를 그대로 찍지 않는다.** 워커·엔진이 내보내는 메시지는
'왜 그렇게 판단했는지'까지 서술하는 긴 문장이고(로그 = 근거 기록), 거기에 COM
브리지 배관·청크별 진행·안내 문단이 섞여 300px 폭 패널에서는 글자 벽이 된다
(사용자 지적 2026-07-23). 그래서 **표시 계층에서만** 세 가지를 적용한다:
  ① 저정보 라인 숨김(_DROP·_ITEM_RE)      — 배관/설명/개별 항목
  ② 핵심 키워드 요약(_RULES)              — 사유 괄호·부연 절 제거, 수치는 보존
  ③ 반복 진행 라인 합침(coalesce key)      — 'AI 분석 n/m 청크'는 한 행이 갱신

⚠ **화면 로그의 항목 표기 규약(사용자 지정 2026-07-31 — 새 로그를 더할 때도 지킬 것).**
  · 개별 예시('원문' → '교정' 같은 낱말 나열)는 **화면에 절대 내지 않는다.** 진단이
    필요하면 워커/엔진이 `      · …` 들여쓴 **불릿 라인**으로 원문 로그에만 남긴다
    (_ITEM_RE가 선두 불릿만 보고 통째로 숨긴다 — 문구별 _DROP 등록 불필요).
  · 화면에 낼 것은 **집계뿐**이다 — 반드시 `n건` 형태의 수치를 담는다.
  · 모든 표시 라인은 선두에 관련 `[태그]`를 단다. 태그 없는 라인은 만들지 않는다.
  ⇒ 요컨대 **불릿 = 원문 로그 전용 상세, `[태그] … n건` = 화면**이라는 2층 규약이다.
`self._entries`에는 **원문을 그대로** 쌓는다 — get_proofreading_log()(완료
대시보드)와 사후 디버깅이 원문에 의존하므로 요약은 화면에만 적용한다.
err 레벨은 숨김·요약·말끝 잘림에서 모두 제외한다(진단 정보 보존).

레이아웃은 QTextTable 2단 그리드(시각 | 내용)다. 과거엔 한 블록에 '시각 + 내용'을
&nbsp;로 이어 붙여서, 내용이 2줄 이상이면 둘째 줄이 시각 열 밑으로 흘러 정렬이
무너졌다. 표 셀은 자기 열 안에서만 줄바꿈되므로 시각 열을 침범할 수 없다.
"""

import re
import time

from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QBrush, QColor, QFont, QFontMetrics, QTextBlockFormat, QTextCursor,
    QTextFrameFormat, QTextLength, QTextOption, QTextTableCellFormat,
    QTextTableFormat,
)
from PySide6.QtWidgets import QFrame, QVBoxLayout, QTextEdit

from ui.styles.theme import current_palette


_ERR_KW  = ("오류", "에러", "Exception", "Traceback", "✕", "치명")
_WARN_KW = ("경고", "⚠", "건너뜀", "스킵", "ℹ", "주의")
_OK_KW   = ("✓", "완료", "성공")

# 교정교열과 무관한 HWP 처리 배관(plumbing) 로그 — 완료 보고서에선 제외
_PLUMBING_KW = (
    "[Worker stderr]", "편집기:", "HWP 브리지", "Dispatch", "[보안]",
    "보안 모듈", "[변환]", "버전:", "SaveAs", "python.exe", "재오픈",
)


def _infer_level(msg: str) -> str:
    for kw in _ERR_KW:
        if kw in msg:
            return "err"
    for kw in _WARN_KW:
        if kw in msg:
            return "warn"
    for kw in _OK_KW:
        if kw in msg:
            return "ok"
    return "info"


# ══════════════════════════════════════════════════════════════
# ▌표시 요약 — 원문 로그 → 한 줄 키워드
# ══════════════════════════════════════════════════════════════

# 화면에서 통째로 숨길 라인(부분 문자열). err 레벨은 예외적으로 표시한다.
_DROP = (
    # ── HWP COM 브리지 배관(사용자에게 의미 없음)
    "[Worker stderr]", "[Worker stdout]", "편집기:", "HWP 브리지",
    "Dispatch", "[보안]", "보안 모듈", "[변환]", "SaveAs", "python.exe", "재오픈",
    "HWPX 직접 편집 모드",
    # ── 매 실행 동일한 안내 문단
    "대부분은 작가 의도",
    # ── 청크별 상세(‘AI 분석 n/m 청크’ 한 행에 흡수됨)
    "이 청크 의심 단어",
    # ── 내부 재시도 세부
    "재시도는 글로서리",
    # ── 파일명 중복([대상파일] 라인과 같은 정보)
    "적용 대상 파일",
    # ── 소요 시간 어림 안내 — 단계 마커([사전(국립국어원) 분석 시작])가 대신한다
    "문서가 큽니다",
    # ── 각주 분류 집계(사용자 지정 2026-07-30) — 미리보기 [각주] 표지로 이미 보인다
    "등 컨트롤", "그중 실제 각주",
    # ⚠ 이음매 정합·본문 대조 등의 **개별 판정 라인은 여기 적지 않는다** — 선두 불릿
    #   규약(_ITEM_RE)이 문구와 무관하게 전부 숨긴다. 새 상세 로그를 문구별로
    #   등록하다 빠뜨리는 사고를 막으려고 2026-07-31에 규약으로 일반화했다
    #   ('상호 무효화 쌍 → 사용자 결정 …'이 미등록이라 화면에 샜다).
)

# 개별 항목(상세) 라인 — 선두가 불릿이면 **문구 불문** 화면에서 숨긴다.
#   원문 로그에는 남으므로 진단은 그대로 가능하고, 화면에는 부모 요약 라인의
#   '…n건'만 나간다(위 docstring의 항목 표기 규약). 집계 라인은 불릿을 쓰지 말 것 —
#   워커/윈도우는 요약에 '→ '나 '[태그]'를 쓴다.
_ITEM_RE = re.compile(r"^[·•]")

# 선두 마커 — 상태는 색(level)이 표현하므로 글자에서 뺀다.
_LEAD_CHARS = "→·※ℹ⚠✓✕★"

# 표시 문자열 선두의 `[태그]` — 재분류(_retag)와 단계 색(_display_level)이 함께 쓴다.
_TAG_RE = re.compile(r"^\[([^\]]+)\]")

# 태그 재분류 — 같은 파이프라인 단계의 로그를 사용자 어휘 한 태그로 묶는다
#   (사용자 지정 2026-07-28). 아래 _RULES에 명시된 라인은 이미 제 단계 태그를
#   달고 나오므로 여기 오지 않는다 — **규칙 미매칭 라인의 안전망**이다.
#   ⚠ 키워드만 보고 무조건 덮어쓰면 안 된다: "환각 '일관성' 재띄어쓰기 AI 교정
#     N건 제외"는 AI 과교정 필터 로그라 [AI 필터]가 맞는데 [일관성]으로 오분류된다.
#     그래서 _condense에서 **규칙에 걸리지 않은 경우에만** 호출한다.
_RETAG = (
    ("실단어", "문맥 검증"),
    ("일관성", "일관성"),
)


def _retag(m: str) -> str:
    for kw, tag in _RETAG:
        if kw in m:
            body = _TAG_RE.sub("", m, count=1).strip()
            return f"[{tag}] {body}" if body else f"[{tag}]"
    return m

# 세부 라벨 치환 — 파이프라인 내부 명칭을 사용자 어휘로 바꾼다(사용자 지정
#   2026-07-23). 여기 없는 라벨은 원문 그대로 통과한다.
_LABEL = {
    "쉼표 가감": "문장부호 가감",
    "기관·부처 명칭 치환": "고유명사 치환",
    "사전안전망": "안전망",
}


def _relabel(s: str) -> str:
    for a, b in _LABEL.items():
        s = s.replace(a, b)
    return s


def _bucket(s: str) -> str:
    """'규범표기 2 · 띄어쓰기 67' → '규범표기 2 + 띄어쓰기 67'(라벨 치환 포함)."""
    return _relabel(s).replace(" · ", " + ")


# (정규식, 치환, 합침키) — 위에서부터 첫 매칭 적용. 치환은 문자열(역참조 가능)
#   또는 match를 받는 콜러블. 합침키가 같은 라인이 연달아 오면 새 행을 쌓지 않고
#   마지막 행을 갱신한다(청크 진행 등).
#
# ⚠ 출력은 **`[태그] 내용`** 한 형식으로 통일한다(사용자 지정 2026-07-23) —
#   태그가 단계를, 내용이 수치를 담아 세로로 훑을 때 구조가 보인다. 새 규칙을
#   더할 때도 반드시 이 형식을 지킬 것. 워커가 찍는 단계 마커([사전(국립국어원)
#   분석 시작], [사전+결정론규칙 검증 시작] 등)는 이미 이 형식이라 그대로 통과한다.
# ⚠ 그리고 내용에는 **개별 예시가 아니라 `n건` 집계**만 담는다(사용자 지정
#   2026-07-31). 낱말을 보여 주고 싶으면 규칙을 만들지 말고 워커 쪽에서 불릿
#   상세로 내보낼 것 — 화면은 _ITEM_RE가 가리고 원문 로그에만 남는다.
_RULES = tuple((re.compile(p), r, k) for p, r, k in (
    # ── 파일·원고 추출 ─────────────────────────────
    (r"^파일 선택: (.+)$",                        r"[대상파일] \1", ""),
    (r"^파일 선택 취소됨$",                        "[대상파일] 선택 취소", ""),
    (r"^교정 분석을 시작합니다$",                   "[원고 추출 시작]", ""),
    (r"^추출 완료 — (.+?)쪽 · (.+?)\s*글자$",       r"[원고 추출 완료] \1페이지 · \2자", ""),
    (r"^추출 완료 — (.+?)\s*글자$",                r"[원고 추출 완료] \1자", ""),

    # ── 사용자 첨부 사전(모든 교정보다 앞서는 최선행 계층) ─
    #   ⚠ 원문 로그를 그대로 통과시키면 안 된다 — 전부 34자를 넘어 `—` 앞에서 잘리고
    #     **수치가 사라진다**(memory `compound-family-consistency-stage`의 그 함정).
    (r"^\[사용자 사전\] '.+?' 로드 — 낱말 ([\d,]+)건 · 띄어쓰기 통일 ([\d,]+)건 · "
     r"보호 용어 ([\d,]+)건$",
     r"[사용자 사전] 낱말 \1건 · 띄어쓰기 \2건 · 보호 \3건 등록", ""),
    (r"^\[사용자 사전\] 다른 교정 ([\d,]+)건의 띄어쓰기.*$",
     r"[사용자 사전] 다른 교정 \1건의 띄어쓰기를 사전에 맞춤", ""),
    (r"^\[사용자 사전\] 등재 용어 ([\d,]+)건을 미등재어.*$",
     r"[사용자 사전] 미등재어 목록에서 \1건 제외", ""),
    (r"^\[사용자 사전\] 본문에서 찾은 등재 교정 ([\d,]+)건.*$",
     r"[사용자 사전] 교정 \1건 추가 · 수락 상태로 표시", ""),
    (r"^\[사용자 사전\] 같은 원문을 다르게 고치려던 교정 ([\d,]+)건.*$",
     r"[사용자 사전] 충돌한 다른 교정 \1건 대체", ""),
    (r"^\[사용자 사전\] 등록 용어를 건드리는 다른 교정 ([\d,]+)건.*$",
     r"[사용자 사전] 등록 용어 보호 · 다른 교정 \1건 제외", ""),
    (r"^\[사용자 사전\] 사용할 수 있는 항목이 없.*$",
     "[사용자 사전] 사용할 항목 없음 · 기존 로직만 수행", ""),
    (r"^\[사용자 사전\] (?:파일을 찾을 수 없|파일을 열 수 없|읽는 중 오류|openpyxl).*$",
     "[사용자 사전] 파일을 읽지 못함 · 사전 없이 진행", ""),

    # ── 사전 스크리닝 ──────────────────────────────
    (r"^강제 줄 나눔 ([\d,]+)곳 복원.*$",             r"[추출] 강제 줄 나눔 \1곳 복원", ""),
    (r"^사전 미등재/비표준 어휘 ([\d,]+)개 발견.*$",
     r"[표준국어대사전+우리말샘 DB] 미등재 · 비표준 \1건 탐지", ""),
    (r"^우리말샘 API: .*?실재어 ([\d,]+)건.*$",      r"[우리말샘 API] 실재어 \1건 제외", ""),
    (r"^우리말샘 API 오류\((.*?)\).*$",              r"[우리말샘 API] 오류(\1) · 온라인 확인 생략", ""),
    (r"^온용어 API: .*?전문용어 ([\d,]+)건.*$",      r"[온용어 API] 전문용어 \1건 제외", ""),
    (r"^온용어 API 일일 한도.*$",                   "[온용어 API] 일일 한도 초과", ""),
    (r"^사전 등재어 오플래그 억제:.*$",              "[사전] 등재어 오플래그 억제", ""),

    # ── AI 생성 ───────────────────────────────────
    (r"^\[AI\] .*분석 시작$",                      "[AI (Gemini) 분석 시작]", ""),
    (r"^\[AI\] 분석 중…?\s*(\d+)/(\d+) 청크$",      r"[AI 분석] \1/\2 청크 분석 진행", "ai_chunk"),
    (r"^AI 교정 제안: ([\d,]+)건$",                r"[AI 분석] 교정 \1건 제안", ""),
    (r"^\[AI\] 같은 원문을 다르게 고친 제안 ([\d,]+)건.*$",
     r"[AI 분석] 같은 원문 다른 교정 \1건 · 먼저 나온 제안 유지", ""),
    (r"^1차 확정 교정 항목: ([\d,]+)건$",           r"[AI (Gemini) 분석 완료] 교정 \1건 확정", ""),
    (r"^\[AI\] AI 분석 제외 모드.*$",               "[AI 분석] 제외 모드 · 사전·규칙만 수행", ""),
    (r"^\[AI\] 취소 신호 감지.*$",                  "[AI 분석] 중단(취소)", ""),
    (r"^\[AI\] 모델 자동 전환: (.+)$",              r"[AI 모델] 전환 · \1", ""),
    (r"^\[AI\] '(.+?)' 사용 불가.*$",               r"[AI 모델] '\1' 사용 불가", ""),
    (r"^\[AI\] '(.+?)' 한도 소진.*$",               r"[AI 모델] '\1' 한도 소진", ""),
    (r"^\[AI\] 모든 후보 모델의 한도.*$",            "[AI 모델] 전 모델 한도 소진 · 재시도", ""),
    (r"^\[AI\] 일시 오류.*$",                      "[AI 오류] 일시 오류 · 재시도", ""),
    (r"^\[AI\] 호출 타임아웃.*$",                   "[AI 오류] 호출 타임아웃", ""),
    (r"^\[AI\] API 호출 오류.*$",                  "[AI 오류] 호출 실패 · 재시도 소진", ""),
    (r"^\[AI\] 출력 상한 도달.*$",                  "[AI 오류] 출력 상한 도달 · 재구성 호출", ""),
    (r"^\[AI\] (?:JSON .*?복구|절단 응답 부분 복구).*$", "[AI 오류] 응답 부분 복구", ""),
    (r"^\[AI\] 올바른 JSON 응답 없음.*$",            "[AI 오류] 응답 없음 · 청크 스킵", ""),
    (r"^\[AI\] JSON 파싱 오류.*$",                 "[AI 오류] JSON 파싱 실패", ""),
    (r"^오류: AI 분석 전체 실패 — (\d+)/(\d+) 청크.*$", r"[AI 오류] 전체 실패 · \1/\2 청크", ""),
    (r"^AI 청크 (\d+)/(\d+) 실패.*$",              r"[AI 오류] 청크 \1/\2 실패", ""),

    # ── 실단어 오류 = 문맥 검증(사전이 못 잡는 등재어 오타) ─
    #   원문 태그는 [실단어]지만 화면에선 [문맥 검증]으로 묶는다(사용자 지정 2026-07-28).
    (r"^\[실단어\] 형태소 (?:분석 비활성|빈도 집계 실패).*$",
     "[문맥 검증] 형태소 분석 불가 · 스킵", ""),
    (r"^\[실단어\] 후보 상한 ([\d,]+)건 도달.*$",     r"[문맥 검증] 후보 상한 \1건 도달 · 이후 절단", ""),
    (r"^\[실단어\] 후보 없음$",                      "[문맥 검증] 실단어 후보 없음", ""),
    (r"^\[실단어\] 후보 ([\d,]+)건.*$",              r"[문맥 검증] 실단어 후보 \1건 · AI 검증 요청", ""),
    (r"^\[실단어\] AI 검증 — 후보 ([\d,]+)건 중 ([\d,]+)건 통과$",
     r"[문맥 검증] AI 검증 \1건 중 \2건 통과", ""),
    (r"^\[실단어\] AI 검증 결과 없음.*$",             "[문맥 검증] AI 검증 결과 없음 · 카드 미생성", ""),
    (r"^\[실단어\] 방향 없는 카드 ([\d,]+)건.*$",      r"[문맥 검증] 교정 방향 없던 카드 \1건 → 오타 교정안 제시", ""),
    (r"^\[실단어\] 다른 카드와 방향이 갈린 자리 ([\d,]+)건.*$",
     r"[문맥 검증] 방향이 갈린 교정 \1건 · 검수로 내림", ""),
    (r"^\[실단어\] 탐지 스킵.*$",                    "[문맥 검증] 실단어 탐지 스킵", ""),
    (r"^실단어 오타 검수 카드 ([\d,]+)건 추가$",       r"[문맥 검증] 실단어 오타 검수 카드 \1건 추가", ""),

    # ── 일관성(청크 간 비결정성 보정 · 문서 전체 표기 통일) ─
    #   ⚠ 아래 'AI 과교정 필터'보다 먼저 둔다 — "환각 '일관성' 재띄어쓰기 …건 제외"는
    #     일관성 단계가 아니라 AI 필터 로그라 [AI 필터]로 남아야 하고, 그건 ^일관성
    #     앵커에 걸리지 않는다(키워드 포함만으로 덮어쓰지 않는 이유).
    (r"^일관성 보정: 변형 단어 ([\d,]+)건.*$",        r"[일관성] 변형 단어 \1건 보정 추가", ""),
    (r"^일관성 가드: 사전 표제어 ([\d,]+)건.*$",       r"[일관성] 사전 표제어 \1건 전파 차단", ""),
    (r"^일관성: 조사형으로 대체된 bare 교정 ([\d,]+)건.*$",
     r"[일관성] 조사형 중복 교정 \1건 제거", ""),
    (r"^일관성: 조사 변형 신뢰도 통일 ([\d,]+)건.*$",   r"[일관성] 조사 변형 신뢰도 \1건 통일", ""),

    # ── AI 과교정 필터(구체 규칙을 일반 규칙보다 먼저) ──
    (r"^본문 대조: .*?([\d,]+)건 제외.*$",           r"[검증] 본문 불일치 \1건 제외", ""),
    (r"^문서 대조: .*?([\d,]+)건 제외.*$",           r"[검증] 문서 미검출 \1건 제외", ""),
    (r"^(.+?)\s*AI 교정 ([\d,]+)건 검수 카드로 강등.*$",
     lambda m: f"[AI 필터] {_relabel(m.group(1))} {m.group(2)}건 검수 필요", ""),
    (r"^(.+?)\s*(?:AI )?교정 ([\d,]+)건 제외.*$",
     lambda m: f"[AI 필터] {_relabel(m.group(1))} {m.group(2)}건 제외", ""),

    # ── 사전·결정론 규칙 검증 ───────────────────────
    #   (일관성 보정은 위 '일관성' 절로 이관 — 2026-07-28)
    (r"^빈출 미등재어 ([\d,]+)건 검수 카드 제외.*$",   r"[검증] 빈출 미등재어 \1건 제외", ""),
    # ('(이하 …)' 같은 예시 표기는 화면에서 뺀다 — 규약상 집계만)
    (r"^저자 선언 약칭 ([\d,]+)건 검수 카드 제외.*$",  r"[검증] 저자 선언 약칭 \1건 제외", ""),
    (r"^한자 병기 독음 ([\d,]+)건 검수 카드 제외.*$",  r"[검증] 한자 병기 독음 \1건 제외", ""),
    (r"^원어 병기 고유명사 ([\d,]+)건 검수 카드 제외.*$", r"[검증] 원어 병기 고유명사 \1건 제외", ""),
    # 억제 '사유별 내역'은 괄호에 담겨 원문 로그에만 남고 화면엔 합계만 나간다.
    #   이 라인 자체를 숨기지 말 것 — 미등재어가 어디서 사라졌는지 보여주는 유일한 창이다.
    (r"^미등재어 검수 카드 억제 ([\d,]+)건.*$",       r"[검증] 검수 카드 억제 \1건", ""),
    (r"^안전망 재개방 ([\d,]+)건.*$",                r"[검증] 안전망 재개방 \1건 복구", ""),
    (r"^적용 정합성: 조사 변형 교정 ([\d,]+)건.*$",    r"[검증] 조사 변형 \1건 제외", ""),
    (r"^교정 합성: .*?([\d,]+)건을 한 카드로.*$",      r"[검증] 교정 합성 \1건 통합", ""),
    (r"^괄호 뒤 조사 받침 호응 보정 ([\d,]+)건.*$",    r"[검증] 괄호 뒤 조사 보정 \1건", ""),
    (r"^닫는 부호 안으로 옮긴 조사 위치 복원 ([\d,]+)건.*$", r"[검증] 괄호 안 조사 위치 복원 \1건", ""),
    (r"^결정론 조사 규칙과 같은 AI 교정 ([\d,]+)건.*$", r"[검증] 조사 규칙과 같은 AI 교정 \1건 규칙 카드로", ""),
    (r"^사이시옷 규칙과 같은 AI 교정 ([\d,]+)건.*$",   r"[검증] 사이시옷 규칙과 같은 AI 교정 \1건 규칙 카드로", ""),
    (r"^\[문장부호\] 따옴표 방향 반대 ([\d,]+)건.*$",   r"[문장부호] 따옴표 방향 \1건 검수", ""),
    (r"^신뢰도 낮음 ([\d,]+)건은 자동 적용에서 제외.*$", r"[검증] 저신뢰 \1건 자동 적용 제외", ""),
    # (개별 충돌 라인은 워커가 불릿 상세로 내보내 _ITEM_RE가 숨긴다 — 아래 집계만 표시)
    (r"^사내 용어 충돌 ([\d,]+)건.*$",               r"[검증] 사내 용어 충돌 \1건 · 국가 표준 우선", ""),

    # ── 결과 집계 ─────────────────────────────────
    (r"^사전·규칙 자동 교정 (.+?) = ([\d,]+)건$",
     lambda m: f"[결과] 자동교정 {m.group(2)}건 ({_bucket(m.group(1))})", ""),
    (r"^검수 카드\(검토 필요\) (.+?) = ([\d,]+)건$",
     lambda m: f"[결과] 검수필요 {m.group(2)}건 ({_bucket(m.group(1))})", ""),
    (r"^분석 완료 — 교정 ([\d,]+)건$",               r"[분석 완료] 교정제안 \1건 확정", ""),
    (r"^교정할 항목이 없습니다$",                    "[분석 완료] 교정할 항목 없음", ""),
    (r"^본문 ([\d,]+)곳에 해당.*$",                 r"[적용 대상] 본문 \1항목 (반복 포함)", ""),

    # ── 적용 ──────────────────────────────────────
    (r"^교정 적용을 시작합니다$",                    "[교정 적용 시작]", ""),
    (r"^적용 결과: 적용 ([\d,]+)건 · 본문 ([\d,]+)곳 치환 · 실패 ([\d,]+)건$",
     r"[적용] 적용 \1건 · 본문 \2곳 · 실패 \3건", ""),
    (r"^부분 반영 ([\d,]+)건 —.*$",                r"[적용] 부분 반영 \1건 · 원문 위치 확인", ""),
    (r"^초과 반영 ([\d,]+)건 —.*$",                r"[적용] 초과 반영 \1건 · 원문 위치 확인", ""),
    (r"^실패 ([\d,]+)건 중 ([\d,]+)건은 이미 반영된.*?실제 실패 ([\d,]+)건.*$",
     r"[적용] 실패 \1건 중 \2건 기반영 · 실제 실패 \3건", ""),
    (r"^검수 모드 —.*?검수 ([\d,]+)건.*$",           r"[검수 모드] 검수 \1건 · 정오표만 생성", ""),
    (r"^적용 취소 —.*$",                           "[적용 취소] 원본 무변경", ""),
    (r"^저장 중: (.+)$",                           r"[저장] \1", ""),
    (r"^저장 완료$",                               "[저장 완료]", ""),
    (r"^완료 — 적용 (.+)$",                        r"[적용 완료] 적용 \1", ""),
    (r"^검수 완료 — 검수 ([\d,]+)건.*$",             r"[검수 완료] 검수 \1건 정오표 기록", ""),
    (r"^정오표 수동 생성 완료: (.+)$",               r"[정오표] \1", ""),
    (r"^취소 요청 —.*$",                           "[취소 요청] 작업 중단", ""),

    # ── 업데이트(확인·설치) ────────────────────────
    #   core/updater.py는 GUI를 모르므로 태그 없이 '✔/✗ …'만 찍는다 → 태그는 여기서 단다.
    (r"^새 버전 (.+?) 확인.*$",                      r"[업데이트] 새 버전 \1 확인", ""),
    (r"^작업이 끝난 뒤 사이드바.*$",                  "[업데이트] 작업 종료 후 설치 가능", ""),
    (r"^[✔✓]\s*데이터 설치 완료\(([\d,]+)\s*단어\).*$", r"[업데이트 완료] 사전 데이터 \1단어 설치", ""),
    (r"^[✔✓]\s*업데이트 준비 완료.*$",                "[업데이트 완료] 앱 종료 시 자동 교체", ""),
    (r"^[✗✕]\s*데이터 무결성 실패.*$",                "[업데이트 오류] 데이터 무결성 실패 · 설치 취소", ""),
    (r"^[✗✕]\s*(?:데이터|앱) 패키지.*$",              "[업데이트 오류] 패키지 구성 오류 · 설치 취소", ""),
    (r"^[✗✕]\s*(?:데이터 설치|앱 업데이트) 실패.*$",   "[업데이트 오류] 설치 실패", ""),
    (r"^[✗✕]\s*개발 환경에서는.*$",                   "[업데이트] 개발 환경 · 자동 설치 안 함", ""),

    # ── 부가 기능(학습·계정·큐레이션) ───────────────
    (r"^\[학습\] 교정 결정 ([\d,]+)건을.*$",         r"[학습] 교정 결정 \1건 큐 기록", ""),
    (r"^\[학습\] 이벤트 기록 스킵.*$",               "[학습] 이벤트 기록 스킵", ""),
    # 파이프라인 단계 스킵 — '[X] 후처리 실패 (스킵): 예외' → '[X] 후처리 실패 스킵'
    (r"^\[([^\]]+)\]\s*(.+?)\s*\(?(스킵|건너뜀)\)?[:：].*$", r"[\1] \2 \3", ""),
))

# 규칙에 걸리지 않은 긴 문장은 첫 절(' — ' 앞)만 남긴다. err는 예외(원문 유지).
_TAIL_TRIM_OVER = 34


def _condense(msg: str, lvl: str):
    """원문 로그 한 줄 → (표시 문자열, 합침키). 숨길 라인이면 None."""
    raw = (msg or "").strip()
    if not raw:
        return None
    if lvl != "err":
        if any(kw in raw for kw in _DROP):
            return None
        if _ITEM_RE.match(raw):
            return None

    m = raw.lstrip()
    while m and m[0] in _LEAD_CHARS:
        m = m[1:].lstrip()
    m = m.rstrip("…")
    m = re.sub(r"([가-힣])\.$", r"\1", m)

    for rx, repl, key in _RULES:
        if rx.match(m):
            return rx.sub(repl, m).strip(), key

    if lvl != "err":
        # 꼬리 사유 괄호 제거 — '…제외 (거짓 검수 방지)'
        m = re.sub(r"\s*\([^()]{6,}\)\s*$", "", m).strip()
        if len(m) > _TAIL_TRIM_OVER:
            head = re.split(r"\s—\s", m, 1)[0].strip()
            if len(head) >= 8:
                m = head
        m = _retag(m)      # 규칙 미매칭 라인만 — 명시 규칙의 단계 태그는 건드리지 않는다
    return m, ""


# ══════════════════════════════════════════════════════════════

_TS_FONT_PX  = 11
_MSG_FONT_PX = 12
_TS_GUTTER   = 12      # 시각 열 우측 여백(px)
_ROW_PAD     = 3       # 셀 상하 여백 → 행 간격
_LINE_HEIGHT = 140     # 내용 줄간격(%) — 2줄 이상 wrap될 때 가독성
_SEP_TOP_PAD = 11      # 단계 구분선 아래 여백(구분선~시작 라인 사이)

# 태그(선두 [ … ])로 단계 표시를 강제한다 — 파이프라인을 세로로 훑을 때
#   '시작 → 완료' 리듬이 색으로 먼저 읽히게 하기 위함(사용자 지정 2026-07-23).
#   ⚠ err만은 유지한다. 실패 라인을 초록 '완료'로 칠하면 사고를 숨기게 된다
#     (실제로 두 조건이 겹치는 로그는 없지만, 규칙이 그렇게 남으면 언젠가 겹친다).
#   ⚠ _TAG_RE는 위쪽 '표시 요약' 절에 있다(_retag과 공용).


def _display_level(text: str, lvl: str) -> str:
    if lvl == "err":
        return lvl
    m = _TAG_RE.match(text or "")
    if not m:
        return lvl
    tag = m.group(1)
    if "완료" in tag:
        return "ok"
    if "시작" in tag:
        return "start"
    return lvl


def _level_color(pal, lvl: str) -> str:
    """레벨 → 색. 활동 패널과 완료 화면이 같은 표를 쓴다(단일 출처)."""
    return {
        "err":   pal["log_err"],
        "warn":  pal["log_warn"],
        "ok":    pal["log_ok"],
        "start": pal["log_start"],
        "info":  pal["text_sub"],
    }.get(lvl, pal["text_sub"])

# ⚠ PySide6의 setLineHeight(height, heightType)는 heightType을 **int**로 받는다
#   (LineHeightTypes Enum 객체를 그대로 넘기면 TypeError, int()도 불가) → .value.
_PROPORTIONAL = QTextBlockFormat.ProportionalHeight.value


class ActivityPanel(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._entries = []     # (time_str, level, msg) — **원문 그대로**
        self._rows    = []     # (time_str, level, text, key) — 화면 표시본
        self._table   = None   # QTextTable(2단 그리드) — 첫 로그에서 생성
        self._build_ui()

    def _build_ui(self):
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(0, 0, 0, 0)
        self._root.setSpacing(0)

        from ui.widgets.components import section_card
        frame, body = section_card("진행 및 결과", "clipboard-check")

        # 로그 영역 — 2단 그리드(QTextTable)로 렌더한다.
        self._log = QTextEdit()
        self._log.setReadOnly(True)
        self._log.setPlaceholderText("작업을 시작하면 여기에 진행 내역이 누적됩니다.")
        self._log.setLineWrapMode(QTextEdit.WidgetWidth)
        # 한글·긴 영문 토큰이 열 최소폭을 밀어 가로 스크롤을 만들지 않도록 어디서나 줄바꿈.
        self._log.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self._log.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body.addWidget(self._log, 1)

        self._root.addWidget(frame)

    # ══════════════════════════════════════════════
    # 2단 그리드 렌더
    # ══════════════════════════════════════════════
    def _ts_column_width(self) -> int:
        f = QFont(self._log.font())
        f.setPixelSize(_TS_FONT_PX)
        return QFontMetrics(f).horizontalAdvance("00:00:00") + _TS_GUTTER

    def _ensure_table(self):
        if self._table is not None:
            return self._table
        fmt = QTextTableFormat()
        fmt.setBorder(0)
        fmt.setBorderStyle(QTextFrameFormat.BorderStyle_None)
        fmt.setCellSpacing(0)
        fmt.setCellPadding(_ROW_PAD)
        fmt.setMargin(0)
        fmt.setPadding(0)
        # ⚠ 셀 단위 테두리(단계 구분선)는 borderCollapse가 켜져 있어야 그려진다.
        #   표 자체 테두리는 위에서 0/None이라 이걸 켜도 외곽선은 생기지 않는다.
        fmt.setBorderCollapse(True)
        fmt.setWidth(QTextLength(QTextLength.PercentageLength, 100))
        # 시각=고정폭, 내용=나머지 전부(VariableLength). 내용은 자기 셀 안에서만
        #   줄바꿈되므로 여러 줄이 돼도 시각 열을 침범하지 않는다.
        fmt.setColumnWidthConstraints([
            QTextLength(QTextLength.FixedLength, self._ts_column_width()),
            QTextLength(QTextLength.VariableLength, 0),
        ])
        cur = self._log.textCursor()
        cur.movePosition(QTextCursor.End)
        self._table = cur.insertTable(1, 2, fmt)
        self._table_filled = 0     # 표는 빈 행 1개로 시작 → 첫 항목이 그 행을 씀
        return self._table

    def _sep_cell_format(self, pal) -> QTextTableCellFormat:
        """단계 구분선 — '[… 시작]' 행 셀의 위쪽 테두리로 그린다.

        별도의 구분선 '행'을 만들지 않는 이유: _rows/get_proofreading_log()가
        로그 한 줄 = 한 행이라는 전제 위에 서 있고(완료 대시보드·소요시간 계산이
        _log[0][0]을 시각으로 읽는다), 가짜 행을 끼우면 그 전제가 깨진다.
        """
        cf = QTextTableCellFormat()
        cf.setTopBorder(1.0)
        cf.setTopBorderStyle(QTextFrameFormat.BorderStyle_Solid)
        cf.setTopBorderBrush(QBrush(QColor(pal["border"])))
        # 표의 cellPadding은 셀 포맷을 지정하는 순간 이 셀에 한해 무시되므로 다시 준다.
        cf.setTopPadding(_SEP_TOP_PAD)
        cf.setBottomPadding(_ROW_PAD)
        cf.setLeftPadding(_ROW_PAD)
        cf.setRightPadding(_ROW_PAD)
        return cf

    def _write_row(self, row: int, ts: str, lvl: str, text: str):
        pal = current_palette()
        color = _level_color(pal, lvl)
        weight = 600 if lvl in ("ok", "start", "err") else 400
        # 단계 시작 라인 위엔 항상 구분선 — 첫 행만 예외(위에 나눌 것이 없다).
        sep_fmt = self._sep_cell_format(pal) if (lvl == "start" and row > 0) else None
        safe = (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
        cells = (
            f'<span style="color:{pal["text_dim"]}; font-size:{_TS_FONT_PX}px;">{ts}</span>',
            f'<span style="color:{color}; font-size:{_MSG_FONT_PX}px;'
            f' font-weight:{weight};">{safe}</span>',
        )
        bf = QTextBlockFormat()
        bf.setLineHeight(_LINE_HEIGHT, _PROPORTIONAL)
        for col, html in enumerate(cells):
            cell = self._table.cellAt(row, col)
            if sep_fmt is not None:
                cell.setFormat(sep_fmt)
            cur = cell.firstCursorPosition()
            cur.setPosition(cell.lastCursorPosition().position(), QTextCursor.KeepAnchor)
            cur.removeSelectedText()
            cur.insertHtml(html)
            cur.mergeBlockFormat(bf)

    def _append_row(self, ts: str, lvl: str, text: str):
        table = self._ensure_table()
        if self._table_filled:
            table.appendRows(1)
        row = table.rows() - 1
        self._table_filled += 1
        self._write_row(row, ts, lvl, text)

    def _scroll_to_end(self):
        sb = self._log.verticalScrollBar()
        sb.setValue(sb.maximum())

    # ══════════════════════════════════════════════
    # 로그 API
    # ══════════════════════════════════════════════
    def log(self, msg: str, level: str = None):
        self._ingest(time.strftime("%H:%M:%S"), msg, level)

    def export_entries(self) -> list:
        """원문 로그 그대로 — 검토 저장(core/review_session)이 함께 보관한다."""
        return list(self._entries)

    def restore_entries(self, entries):
        """저장해 둔 원문 로그를 **당시 시각 그대로** 다시 쌓는다(화면 요약도 같은 규칙으로)."""
        self.clear()
        for e in entries or []:
            try:
                ts, lvl, msg = e
            except (TypeError, ValueError):
                continue
            self._ingest(str(ts), msg, lvl)

    def _ingest(self, ts: str, msg: str, level: str = None):
        msg = (msg or "").rstrip()
        if not msg:
            return
        lvl = level or _infer_level(msg)
        self._entries.append((ts, lvl, msg))      # 원문 보존(완료 보고서·디버깅용)

        shown = _condense(msg, lvl)
        if shown is None:
            return
        text, key = shown
        if not text:
            return
        lvl = _display_level(text, lvl)      # 태그([… 시작]/[… 완료])가 레벨을 이긴다
        # 같은 종류의 진행 라인은 새 행을 쌓지 않고 마지막 행을 갱신
        if key and self._rows and self._rows[-1][3] == key and self._table is not None:
            self._rows[-1] = (ts, lvl, text, key)
            self._write_row(self._table.rows() - 1, ts, lvl, text)
        else:
            self._rows.append((ts, lvl, text, key))
            self._append_row(ts, lvl, text)
        self._scroll_to_end()

    def _render_all(self):
        """테마 전환 등 전체 재렌더 — 이미 요약된 표시본(_rows)만 다시 그린다."""
        rows = list(self._rows)
        self._log.clear()
        self._table = None
        for ts, lvl, text, _key in rows:
            self._append_row(ts, lvl, text)
        self._scroll_to_end()

    def get_proofreading_log(self):
        """완료 보고서용 로그 — **화면에 보이는 것과 같은 요약본**을 준다.

        ⚠ 과거엔 원문(_entries)을 주고 result_panel이 자기만의 큐레이션을 한 번 더
        했다. 규칙이 두 벌이라 같은 실행의 로그가 두 화면에서 다르게 읽혔고,
        표기를 바꿀 때마다 양쪽을 맞춰야 했다 → 표시본(_rows)으로 일원화한다
        (사용자 지시 2026-07-23). 원문이 필요하면 `self._entries`를 직접 본다.

        HWP 배관 로그는 여기서도 제외한다 — _DROP이 이미 걸러내지만 err 레벨은
        _DROP을 통과하므로(진단 보존) 완료 보고서용으로 한 번 더 막는다.
        반환: [(time_str, level, text), ...]
        """
        return [(ts, lvl, text) for ts, lvl, text, _key in self._rows
                if not any(kw in text for kw in _PLUMBING_KW)]

    def clear(self):
        """새 파일에서만 호출 — 로그 초기화."""
        self._entries.clear()
        self._rows.clear()
        self._table = None
        self._log.clear()

    # ══════════════════════════════════════════════
    # 테마
    # ══════════════════════════════════════════════
    def refresh_theme(self):
        self._render_all()
