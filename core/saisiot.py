"""
core/saisiot.py — 사이시옷 표기 결정론 (워커 [5.8.3])
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
'최소값'→'최솟값'·'이사짐'→'이삿짐'(사이시옷 빠짐)과 '갯수'→'개수'·'윗층'→'위층'(필요 없는 사이시옷)을
**사전 사실로만** 고친다. 계기(2026-12-18 오류 보고): 최소값·최대값을 놓쳤다.

왜 놓쳤나 — '최소값'은 어느 사전에도 없고 norm_map에도 없다(우리말샘이 '규범 표기는 X이다' 안내를
달아 둔 낱말만 norm_map에 든다 — '초기값'·'진리값'은 들어 있다). kiwi는 '최소/NNG 값/NNG'로 읽어
정상 복합어로 통과시키고, 한 낱말로 읽는 '근사값'은 안전망이 '사전 미등재'로만 띄운다(고칠 말 없음).

⚠ **규칙으로 추측해 치환하지 않는다**(설계도 §6.6: 사이시옷 규칙 자동치환 금지 — 한자어+한자어 예외·
  발음 의존). 카드는 아래 넷이 **모두** 성립할 때만 낸다 — 판정의 근거는 언제나 표준국어대사전이다.
  ① 원문 X는 표준국어대사전 표제어가 아니다.
  ② 사이시옷을 더한(뺀) Y는 표준국어대사전 표제어다(우리말샘에만 있으면 아래 (나) — 검수).
  ③ 앞 성분 A·뒤 성분 B가 둘 다 사전 명사다(Y가 A+B 합성어라는 증거).
  ④ 원고 **문맥**(core.doc_analysis 1순위 읽기)이 그 자리를 명사(NNG/NNP)로, X의 양 끝을 형태소
     경계로 읽는다. 앞뒤 성분 경계도 형태소 경계이거나, kiwi가 X를 통째 한 명사로 읽어야 한다.
  ⇒ 사전 쌍을 도는 게 아니라 '원고의 어절 → 후보 → 사전 확인 → 문맥 확인' 순이다. 부분 문자열만
    보면 '고기간→고깃간'·'비스이→비슷이'(코퍼스 실측)가 나온다 — ④가 그 문을 닫는다.

  · 거리 1 추측 치환(영구 제거된 Case B)과 다르다 — 고칠 말을 고르는 게 아니라 '사이시옷 하나'라는
    한 가지 변형만, 사전이 정답형을 표제어로 증언할 때만 쓴다.
  · `unsure=True`(워커가 검수 low로 낸다) 두 경우 —
    (가) 원문 X가 우리말샘에는 있다. '극대값'은 "'극댓값'의 북한어"지만 '자리수'는 자수의 한 방식(다른
        낱말)이다. 런타임 DB엔 뜻풀이가 없어 둘을 가를 수 없다.
    (나) 정답형 Y가 우리말샘에만 있다('목푯값'·'임곗값'·'실젯값' — 표준국어대사전 미수록). 이때는 X가
        어느 사전에도 없고 Y가 norm_map 키(비표준 안내)가 아닐 때만 낸다.
    우리말샘이 X를 '규범 표기는 …'으로 안내하면(norm_map) 그쪽([5.7]) 몫이라 뺀다.
  · 숫자·로마자 바로 뒤의 X는 보지 않는다 — 도로명 주소 '신대방1가길'(가/길 → 갓길, 코퍼스 실측).

GUI-agnostic · 사전·kiwi가 없으면 [] (graceful).
"""
from __future__ import annotations

import re

from . import doc_analysis

_HANGUL_RUN = re.compile(r"[가-힣]+")
_JONG_S = 19                     # 종성 ㅅ
# 사이시옷이 소리로 드러나는 뒷말 첫소리 — 된소리(ㄱㄷㅂㅅㅈ) · ㄴ 덧남(ㄴㅁ) · ㄴㄴ 덧남(ㅇ+ㅣㅑㅕㅛㅠ).
#   '빠짐' 방향의 후보만 이것으로 거른다(속도·안전망 — 정답 여부는 사전이 정한다).
_TENSE_ONSET = frozenset({0, 3, 7, 9, 12})
_NASAL_ONSET = frozenset({2, 6})
_IOTA_MEDIAL = frozenset({20, 2, 6, 12, 17})
_NOUN_TAGS = ("NNG", "NNP")
# 어절당 확인할 등장 수 상한(morph.verb_inflection_lemma와 같은 눈금) — 확인한 등장이 **모두**
#   명사 경계로 읽혀야 한다.
MAX_OCCURRENCES = 4


def _dec(ch: str):
    o = ord(ch) - 0xAC00
    return o // 588, (o % 588) // 28, o % 28


def _comp(i: int, m: int, f: int) -> str:
    return chr(0xAC00 + i * 588 + m * 28 + f)


def _siot_audible(ch: str) -> bool:
    i, m, _f = _dec(ch)
    return i in _TENSE_ONSET or i in _NASAL_ONSET or (i == 11 and m in _IOTA_MEDIAL)


def _candidates(w: str):
    """어절 w 안의 후보 (s, k, e, X, Y, A, B, kind) — 사전·문맥 확인 전(문자열 모양만).

    X = w[s:e], 사이시옷 자리는 X의 k-1번째 음절(문서 기준 w[k-1]). kind는 'missing'(Y = X + ㅅ) 또는
    'extra'(Y = X − ㅅ).
    """
    n = len(w)
    out = []
    for k in range(1, n):
        i, m, f = _dec(w[k - 1])
        if f == 0:
            if not _siot_audible(w[k]):
                continue
            kind, swap = "missing", _comp(i, m, _JONG_S)
        elif f == _JONG_S:
            kind, swap = "extra", _comp(i, m, 0)
        else:
            continue
        for s in range(0, k):
            a_new = w[s:k - 1] + swap
            for e in range(k + 1, n + 1):
                b = w[k:e]
                X = w[s:e]
                Y = a_new + b
                A = a_new if kind == "extra" else w[s:k]   # 사이시옷 없는 앞 성분
                out.append((s, k, e, X, Y, A, b, kind))
    return out


def _lookup(words: set):
    """{낱말: (출처 집합, 품사 집합, 낱말 종류 집합, 표준국어대사전 품사 집합)} — 정확 일치만.

    stdict.db 표제어에는 동형이의 번호 접미('대가01')가 없다(2026-12-18 실측 0건) — 정확 일치로 충분.
    """
    try:
        import nikl_dict
        conn = nikl_dict._get_conn()
    except Exception:
        conn = None
    if conn is None or not words:
        return None
    info = {}
    wl = list(words)
    for i in range(0, len(wl), 400):
        chunk = wl[i:i + 400]
        ph = ",".join("?" * len(chunk))
        try:
            rows = conn.execute(f"SELECT word, source, pos, word_type FROM words WHERE word IN ({ph})",
                                chunk).fetchall()
        except Exception:
            return None
        for word, src, pos, wtype in rows:
            srcs, poss, types, stdposs = info.setdefault(word, (set(), set(), set(), set()))
            srcs.add(src)
            poss.add(pos or "")
            types.add(wtype or "")
            if src == "stdict":
                stdposs.add(pos or "")
    return info


def _norm_target(x: str):
    try:
        import nikl_dict
        return nikl_dict.lookup_norm(x)
    except Exception:
        return None


def _occurrences(text: str, w: str):
    pat = re.compile(r"(?<![가-힣])" + re.escape(w) + r"(?![가-힣])")
    return [m.start() for m in pat.finditer(text)]


def _reads_as_compound(da, text: str, pos: int, w: str, s: int, k: int, e: int,
                       name_risk: bool = False) -> bool:
    """④ 문맥 확인 — 원고 pos의 어절 w에서 [s, e)가 명사로, 양 끝이 형태소 경계로 읽히는가.

    name_risk: X가 사전에 따로 있거나 두 음절이다 — 고유명사 한 덩어리 읽기를 받지 않는다.
    """
    if pos + s > 0 and s == 0:
        prev = text[pos - 1]
        if prev.isdigit() or ("a" <= prev.lower() <= "z"):
            return False                     # '신대방1가길' — 주소·번호 뒤
    toks = da.reading(pos, pos + len(w))
    if not toks:
        return False
    lo, hi, mid = pos + s, pos + e, pos + k
    inner = [t for t in toks if t.end > lo and t.start < hi]
    if not inner or inner[0].start != lo or inner[-1].end != hi:
        return False                         # X의 양 끝이 형태소 경계가 아니다
    if any(t.tag not in _NOUN_TAGS for t in inner):
        return False
    if len(inner) == 1:
        # kiwi가 X를 한 명사로 읽음('근사값'·'갯수'). 이름일 법한 X(사전에 따로 있거나 두 음절)의
        #   고유명사 한 덩어리 읽기는 뺀다('소니'→'솟니' 실측 — 이름은 사이시옷 규칙 밖이다). kiwi는
        #   미등재 복합어도 NNP로 읽으므로('임계값/NNP' 실측) 그 밖의 NNP는 받는다.
        return not (name_risk and inner[0].tag == "NNP")
    return any(t.start == mid for t in inner)  # 성분 경계가 형태소 경계


def find_saisiot_fixes(text: str) -> list:
    """원고의 사이시옷 표기 오류 → [(어절, 교정 어절, 사유, kind, unsure, 원문 낱말들), …] (등장 순).

    kind: 'missing'(사이시옷 빠짐) · 'extra'(필요 없는 사이시옷) · 'mixed'. unsure: 모듈 머리말 (가)·(나)
    — 워커가 검수로 낸다. 원문 낱말들 = 고친 자리의 X(조사 뗀 낱말 — 워커의 빈출 판정용). 한 어절에
    자리가 둘이면 둘 다 고친 교정 어절 하나로 낸다.
    """
    if not text:
        return []
    da = doc_analysis.get(text)
    if da is None:
        return []
    eojeols = list(dict.fromkeys(_HANGUL_RUN.findall(text)))   # 등장 순(set 순회 금지)
    cand = {}
    need = set()
    for w in eojeols:
        if len(w) < 2:
            continue
        cs = _candidates(w)
        if cs:
            cand[w] = cs
            for _s, _k, _e, X, Y, A, B, _kind in cs:
                need.update((X, Y, A, B))
                if _kind == "extra":
                    need.add(X[:_k - _s])        # ㅅ 받침째인 앞 성분(아래 'extra' 가드)
    if not cand:
        return []
    info = _lookup(need)
    if not info:
        return []

    _none = ((), (), (), ())

    def std(x):
        return "stdict" in info.get(x, _none)[0]

    def known(x):
        return bool(info.get(x, _none)[0])

    def noun(x):
        return bool(set(info.get(x, _none)[1]) & {"명사", "대명사"})

    def morpheme(x):
        # 표준국어대사전에 명사·접사로 등재('잇'·'깃' 명사 · '햇-' 접사) — ㅅ 받침이 그 형태소 자체의 것이다.
        #   표준국어대사전만 본다 — 우리말샘엔 '뒷'(명사)도 있어 '뒷풀이'→'뒤풀이'를 막았다(실측).
        return bool(set(info.get(x, _none)[3]) & {"명사", "대명사", "접사"})

    def loan_only(x):
        # 외래어로만 등재 — 사이시옷은 고유어가 낀 합성어(와 한자어 여섯)에만 있다. 외래어 정답형은
        #   우연히 같은 모양일 뿐이다('숏츠'→'쇼츠' — 외래어 표기 교정이지 사이시옷이 아니다).
        t = info.get(x, _none)[2]
        return bool(t) and not (set(t) & {"고유어", "한자어", "혼종어"})

    pre = {}           # 어절 → [(s, k, e, X, Y, kind, unsure)] — 사전 확인만 거친 후보
    for w in eojeols:
        cs = cand.get(w)
        if not cs:
            continue
        hits = []
        for s, k, e, X, Y, A, B, kind in cs:
            if std(X) or not noun(A) or not noun(B) or loan_only(Y):
                continue
            if not std(Y):
                # 정답형이 우리말샘에만 있다('목푯값'·'임곗값'·'실젯값' — 표준국어대사전엔 없음). 원문이
                #   어느 사전에도 없고 정답형이 우리말샘 '규범 표기' 안내 대상(비표준)이 아닐 때만 — 검수.
                #   앞 성분 한 음절은 뺀다 — 우리말샘엔 한 음절+한 음절 낱말이 너무 많다(중국어 원문 옆
                #   음역 '(나집, 로직)'→'낫집', 코퍼스 실측).
                if not known(Y) or known(X) or _norm_target(Y) or len(A) < 2:
                    continue
                unsure = True
            else:
                unsure = False
            if kind == "extra" and (morpheme(X[:k - s]) or known(X)):
                # 군더더기 방향은 'ㅅ이 사이시옷일 때'만 성립한다. 앞 성분이 ㅅ 받침째로 명사·접사면
                #   그 받침은 형태소의 것이고('햇반'=햇-+반 → '해반' 실측 · '잇점'은 이 때문에 놓친다 —
                #   안전망 '사전 미등재'로는 계속 뜬다), 원문이 우리말샘에 있으면 별개 낱말이다
                #   ('갯쑥부쟁이'·'뒷바람' — 정답형 '개쑥부쟁이'·'뒤바람'도 따로 있는 낱말, 실측).
                continue
            if known(X):
                if _norm_target(X):
                    continue    # 우리말샘 '규범 표기' 안내 — norm_map [5.7] 몫
                # 원문이 우리말샘에 있다 — '극대값'('극댓값'의 북한어)일 수도, '자리수'(자수의 한 방식 —
                #   다른 낱말)일 수도 있다. 런타임 DB엔 뜻풀이가 없어 가를 수 없다 → 검수.
                unsure = True
            hits.append((s, k, e, X, Y, kind, unsure))
        if hits:
            pre[w] = hits
    if not pre:
        return []
    # ⑤ ㅅ 음절을 품은 **더 긴 등재어**가 X 밖으로 뻗으면 그 음절은 그 낱말의 것이다 — kiwi가 등재어를
    #   잘게 읽은 자리('봉/놋/방'의 '놋방'→'노방' · '부/싯/깃/통'의 '깃통'→'기통' · '왓치맨'의 '왓치'
    #   →'와치', 데이터셋 실측). 후보가 남은 어절만 부분 문자열을 한 번 더 조회한다.
    subs = set()
    for w in pre:
        n = len(w)
        subs.update(w[i:j] for i in range(n) for j in range(i + 2, n + 1))
    info2 = _lookup(subs - set(info)) or {}

    def known_any(x):
        return known(x) or bool(info2.get(x, _none)[0])

    def owned_by_longer(w, s, k, e, kind):
        """w[i:j](2글자 이상)가 등재어이고 ㅅ 음절(k-1)을 품으며 X=[s, e) 밖으로 뻗는가.

        빠짐 방향에서 성분 경계(k)에서 **끝나는** 등재어는 앞 성분이 길어진 것뿐이라 막지 않는다
        ('쇠고기국밥' — '쇠고기'+'국밥' → '쇠고깃국밥'). 군더더기 방향에선 그것도 막는다('부싯깃통' —
        '부싯깃'의 ㅅ은 그 낱말의 것).
        """
        for i in range(0, k):
            for j in range(max(k, i + 2), len(w) + 1):
                if kind == "missing" and j == k:
                    continue
                if (i < s or j > e) and known_any(w[i:j]):
                    return True
        return False

    out = []
    for w in eojeols:
        hits = pre.get(w)
        if not hits:
            continue
        hits = [h for h in hits if not owned_by_longer(w, h[0], h[1], h[2], h[5])]
        if not hits:
            continue
        occ = _occurrences(text, w)[:MAX_OCCURRENCES]
        if not occ:
            continue
        # 같은 사이시옷 자리(k)에는 가장 긴 X 하나 — 문맥 확인을 통과한 것 중에서.
        hits.sort(key=lambda h: (h[1], -(h[2] - h[0]), h[0]))
        chosen = {}
        for s, k, e, X, Y, kind, unsure in hits:
            if k in chosen:
                continue
            name_risk = known(X) or len(X) <= 2
            if all(_reads_as_compound(da, text, p, w, s, k, e, name_risk) for p in occ):
                chosen[k] = (X, Y, kind, unsure)
        if not chosen:
            continue
        fixed = list(w)
        for k, (X, Y, kind, _u) in chosen.items():
            i, m, _f = _dec(w[k - 1])
            fixed[k - 1] = _comp(i, m, _JONG_S if kind == "missing" else 0)
        fixed = "".join(fixed)
        picks = [chosen[k] for k in sorted(chosen)]
        parts = []
        for X, Y, kind, _u in picks:
            book = "표준국어대사전" if std(Y) else "우리말샘"
            rule = "적는다" if kind == "missing" else "적지 않는다"
            note = (f" · 우리말샘엔 '{X}'도 올라 있음(다른 낱말일 수 있음)" if known(X) else "")
            parts.append(f"{book} 표기는 '{Y}'(사이시옷을 {rule} — 한글 맞춤법 제30항){note}")
        kinds = {p[2] for p in picks}
        out.append((w, fixed, " · ".join(parts),
                    "missing" if kinds == {"missing"} else ("extra" if kinds == {"extra"} else "mixed"),
                    any(p[3] for p in picks),
                    tuple(p[0] for p in picks)))
    return out
