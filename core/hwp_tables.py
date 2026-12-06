"""한/글 원고의 **표 셀 구성**을 파일에서 직접 읽어 추출 글 위의 자리에 맞춘다 — 검토 화면 표시 전용.

왜 필요한가 — 추출(COM `GetText`)은 표를 칸 순서대로 문단을 늘어놓은 글로 준다. 검토 화면이 그 글을
그대로 그리면 표가 세로로 풀린 낱말 목록으로 보여 교정자가 원고와 맞춰 읽기 어렵다(사용자 요청
2026-12-06: "검토 화면에서 표를 원본과 같은 셀 구성으로"). 셀 구성(행·열·병합)만 살리고 표선·음영·
글자 모양은 재현하지 않는다(사용자 결정 — 검은 선으로 충분).

★불변식 — **표시 전용**이다.
  · 추출 글(`full_text`)·오프셋·카드·AI 입력·적용·정오표를 한 글자도 바꾸지 않는다. 이 모듈의 결과는
    검토 미리보기가 `full_text`의 구간을 표 칸에 나눠 그리는 데만 쓴다.
  · 실패는 전부 '그 표는 예전처럼 줄 글로'로 수렴한다(빈 목록·표 단위 탈락). 맞춤이 의심스러우면 버린다
    — 엉뚱한 칸에 글을 넣느니 풀린 글로 보이는 편이 낫다.
  · 칸 구간은 표 구간을 **빈틈없이 나눈다**(겹침·누락 없음) — 표로 그려도 글자가 사라지거나 두 번
    나오지 않는다.

판독(파일 — COM 없음):
  · .hwp  — BodyText/Section{n} 레코드. `CTRL_HEADER`('tbl ') 아래 직계 수준의 `TABLE`(행·열 수) 뒤에
            오는 `LIST_HEADER`가 칸이다: 문단 수 u16 · 속성(6바이트) · 열 주소 u16(오프셋 8) · 행 주소
            u16(10) · 열 병합 u16(12) · 행 병합 u16(14). `TABLE` 앞의 `LIST_HEADER`는 캡션이라 칸이
            아니다. 암호·배포용 문서는 읽지 않는다(빈 목록).
  · 칸 **자기** 문단만 맞춤 기준이다. 칸 문단에 박힌 각주·글상자·중첩 표의 글은 파일에선 문단 뒤에,
    추출에선 박힌 자리(문단 가운데)에 나와 순서가 다르다 — 글자 수만 세어 '끼어든 글'로 받는다(표시는
    바깥 칸 안에 그대로 나온다 — 중첩 표는 칸 안의 줄 글로).
  · .hwpx — Contents/section*.xml의 `tbl`(rowCnt·colCnt) > `tr` > `tc`(`cellAddr` colAddr·rowAddr,
            `cellSpan` colSpan·rowSpan) > `subList` > `p`.
  · 칸 안 문단은 추출에서 문단마다 '\\r\\n'(→ '\\n\\n')로 끝난다. 표 앞뒤에는 컨트롤 경계 줄바꿈이 붙는다.

맞춤(파일 칸 ↔ 추출 글):
  · 공백을 모두 지운 글끼리 견준다(칸·문단 경계 줄바꿈 수의 차이에 흔들리지 않게). 표 첫머리 24자로 자리를
    찾고, 표 전체가 그대로 이어지면 끝. 아니면 그 자리 근처를 `difflib`로 맞추되 표 글자의 90% 이상·
    칸마다 60% 이상이 맞아야 채택한다.
  · 칸 경계는 칸의 첫 글자(공백 아닌) 앞이다. 칸 사이 줄바꿈은 앞 칸 몫이고 표시에서 걷는다.
  · 표는 문서 순서로 찾는다(앞 표 뒤부터). 머리말·글상자 속 표처럼 추출 순서가 다른 표는 처음부터 다시
    찾되 이미 맞춘 표와 겹치면 버린다.
"""

import difflib
import re
import struct
import zipfile
import zlib

_PARA_HEADER, _PARA_TEXT, _CTRL_HEADER, _LIST_HEADER, _TABLE = 66, 67, 71, 72, 77
_TBL_ID = b" lbt"          # 'tbl ' — 컨트롤 ID는 바이트가 뒤집혀 저장된다

# 문단 글의 제어문자(HWP 5.0) — 8 WCHAR짜리(인라인·확장 컨트롤)와 1 WCHAR짜리(글자 컨트롤).
_CTRL8 = set(range(1, 10)) | {11, 12} | set(range(14, 24))

_ANCHOR = 24               # 표 자리를 찾는 첫머리 글자 수(공백 제외)
_MIN_TABLE = 2             # 공백 뺀 글이 이보다 짧은 표는 다루지 않는다(그릴 것이 없다)
_FUZZY_TABLE = 0.9         # 근사 맞춤: 표 글자 중 맞아야 하는 비율
_FUZZY_CELL = 0.6          # 근사 맞춤: 칸마다 맞아야 하는 비율(4자 이상 칸)
_FUZZY_MAX = 60000         # 근사 맞춤을 시도할 표 글 상한(공백 제외) — 넘으면 그 표는 줄 글로
_MAX_CELLS = 5000          # 칸이 이보다 많은 표는 다루지 않는다(그리기 비용)


# ══════════════════════════════════════════════════════════════════════
# ▌판독 — 표 = {"rows", "cols", "cells": [{"r","c","rs","cs","paras"}]}
# ══════════════════════════════════════════════════════════════════════
def _records(buf):
    """(태그, 수준, 본문) — 레코드 헤더는 태그 10비트·수준 10비트·크기 12비트(0xFFF면 뒤 4바이트)."""
    i, n = 0, len(buf)
    while i + 4 <= n:
        (h,) = struct.unpack_from("<I", buf, i)
        i += 4
        size = (h >> 20) & 0xFFF
        if size == 0xFFF:
            if i + 4 > n:
                return
            (size,) = struct.unpack_from("<I", buf, i)
            i += 4
        yield h & 0x3FF, (h >> 10) & 0x3FF, buf[i:i + size]
        i += size


def _para_text(body):
    """PARA_TEXT 본문 → 글. 탭은 '\\t', 줄바꿈은 '\\n', 묶음·고정폭 빈칸은 ' ', 하이픈은 '-'."""
    out, i, n = [], 0, len(body) // 2
    while i < n:
        (ch,) = struct.unpack_from("<H", body, i * 2)
        if ch < 32:
            if ch in _CTRL8:
                if ch == 9:
                    out.append("\t")
                i += 8
                continue
            out.append("\n" if ch == 10 else " " if ch in (30, 31) else "-" if ch == 24 else "")
            i += 1
            continue
        out.append(chr(ch))
        i += 1
    # 보조 평면 글자(사용자 정의 영역 기호 등)는 UTF-16 대리 쌍 두 개로 저장된다 — 한 글자로 합친다.
    return "".join(out).encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def _hwp_section_tables(buf, out):
    recs = list(_records(buf))
    n, i = len(recs), 0
    while i < n:
        tag, lv, body = recs[i]
        if not (tag == _CTRL_HEADER and body[:4] == _TBL_ID):
            i += 1
            continue
        rows = cols = None
        cells, cur = [], None
        j = i + 1
        while j < n and recs[j][1] > lv:
            t2, l2, b2 = recs[j]
            if l2 == lv + 1 and t2 == _TABLE and len(b2) >= 8:
                rows, cols = struct.unpack_from("<HH", b2, 4)
            elif l2 == lv + 1 and t2 == _LIST_HEADER and rows is not None and len(b2) >= 16:
                c, r, cs, rs = struct.unpack_from("<HHHH", b2, 8)
                cur = {"r": r, "c": c, "rs": max(1, rs), "cs": max(1, cs), "paras": [], "nested": ""}
                cells.append(cur)
            elif cur is not None:
                # 칸 **자기** 문단 = 칸 수준(lv+1)의 PARA_HEADER와 바로 뒤 PARA_TEXT(lv+2). 글 없는
                #   빈 문단은 PARA_TEXT가 없다. 그보다 깊은 문단(칸 문단에 박힌 각주·글상자·중첩 표)은
                #   파일에서는 문단 **뒤에** 저장되지만 추출은 박힌 자리(문단 가운데)에 끼워 낸다 —
                #   맞춤 기준에 넣으면 순서가 어긋나 표를 놓친다. 따로 모아 '끼어든 글'로 받는다.
                if t2 == _PARA_HEADER and l2 == lv + 1:
                    cur["paras"].append("")
                elif t2 == _PARA_TEXT and l2 == lv + 2 and cur["paras"]:
                    cur["paras"][-1] = _para_text(b2)
                elif t2 == _PARA_TEXT and l2 > lv + 2:
                    cur["nested"] += _squeeze(_para_text(b2))[0]
            j += 1
        if rows and cols and cells and _has_own_text(cells):
            out.append({"rows": rows, "cols": cols, "cells": cells})
            i = j        # 칸 안 중첩 표는 바깥 칸 안의 줄 글로 — 따로 세지 않는다
        else:
            i += 1       # 자기 글 없는 틀 표(중첩 표·그림만 품음) — 안쪽 표를 표로 찾는다


def _has_own_text(cells):
    return sum(1 for c in cells for p in c["paras"] for ch in p if not ch.isspace()) >= _MIN_TABLE


def _from_hwp(path):
    from core.hwp_styles import _Cfb
    with open(path, "rb") as fp:
        cfb = _Cfb(fp.read())
    flags = struct.unpack_from("<I", cfb.read("FileHeader"), 36)[0]
    if flags & 6:                      # 암호 · 배포용 — 본문이 암호화돼 있다
        return []
    out, k = [], 0
    while True:
        try:
            buf = cfb.read(f"Section{k}")
        except KeyError:
            break
        if flags & 1:
            buf = zlib.decompress(buf, -15)
        _hwp_section_tables(buf, out)
        k += 1
    return out


def _local(e):
    return e.tag.rsplit("}", 1)[-1]


def _hwpx_p_text(p):
    """문단 하나의 **자기** 글 — 중첩 문단(표·글상자 속)은 따로 센다."""
    out = []

    def walk(e):
        for ch in e:
            nm = _local(ch)
            if nm == "p":
                continue
            if nm == "t":
                out.append(ch.text or "")
                for sub in ch:
                    sn = _local(sub)
                    if sn == "tab":
                        out.append("\t")
                    elif sn == "lineBreak":
                        out.append("\n")
                    elif sn in ("nbSpace", "fwSpace"):
                        out.append(" ")
                    elif sn == "hyphen":
                        out.append("-")
                    out.append(sub.tail or "")
                continue
            walk(ch)

    walk(p)
    return "".join(out)


def _hwpx_table(tbl):
    rows, cols = int(tbl.get("rowCnt") or 0), int(tbl.get("colCnt") or 0)
    cells = []
    for tr in tbl:
        if _local(tr) != "tr":
            continue
        for tc in tr:
            if _local(tc) != "tc":
                continue
            addr = next((x for x in tc if _local(x) == "cellAddr"), None)
            span = next((x for x in tc if _local(x) == "cellSpan"), None)
            if addr is None:
                return None
            # 자기 문단 = subList 바로 아래 p. 더 깊은 p(각주·글상자·중첩 표)는 '끼어든 글'(.hwp와 같은 이유).
            own = [p for sub in tc if _local(sub) == "subList" for p in sub if _local(p) == "p"]
            own_ids = {id(p) for p in own}
            nested = "".join(_squeeze(_hwpx_p_text(p))[0]
                             for p in tc.iter() if _local(p) == "p" and id(p) not in own_ids)
            cells.append({"r": int(addr.get("rowAddr") or 0), "c": int(addr.get("colAddr") or 0),
                          "rs": max(1, int((span.get("rowSpan") if span is not None else 1) or 1)),
                          "cs": max(1, int((span.get("colSpan") if span is not None else 1) or 1)),
                          "paras": [_hwpx_p_text(p) for p in own], "nested": nested})
    if not (rows and cols and cells):
        return None
    return {"rows": rows, "cols": cols, "cells": cells}


def _from_hwpx(path):
    import xml.etree.ElementTree as ET
    out = []

    def walk(e):
        for ch in e:
            if _local(ch) == "tbl":
                t = _hwpx_table(ch)
                if t and _has_own_text(t["cells"]):
                    out.append(t)
                    continue        # 칸 안 중첩 표는 바깥 칸 안의 줄 글로
            walk(ch)                # 자기 글 없는 틀 표 — 안쪽 표를 표로 찾는다

    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if re.match(r"Contents/section\d+\.xml$", n)]
        names.sort(key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
        for nm in names:
            walk(ET.fromstring(z.read(nm)))
    return out


def read_tables(path):
    """원고 파일의 표(문서 순서, 중첩 표는 바깥 칸 글로 폄). 읽을 수 없으면 빈 목록."""
    low = (path or "").lower()
    try:
        if low.endswith(".hwpx"):
            return _from_hwpx(path)
        if low.endswith(".hwp"):
            return _from_hwp(path)
    except Exception:
        return []
    return []


# ══════════════════════════════════════════════════════════════════════
# ▌맞춤 — 표 칸 → full_text 구간
# ══════════════════════════════════════════════════════════════════════
def _squeeze(s):
    """공백을 모두 지운 글과, 그 글자마다의 원래 자리."""
    idx = [i for i, ch in enumerate(s) if not ch.isspace()]
    return "".join(s[i] for i in idx), idx


def _grid_ok(t):
    """칸이 표 격자 안에서 겹치지 않는가(병합 범위 포함)."""
    rows, cols = t["rows"], t["cols"]
    seen = set()
    for c in t["cells"]:
        if c["r"] + c["rs"] > rows or c["c"] + c["cs"] > cols:
            return False
        for r in range(c["r"], c["r"] + c["rs"]):
            for k in range(c["c"], c["c"] + c["cs"]):
                if (r, k) in seen:
                    return False
                seen.add((r, k))
    return True


def _map_point(ops, x, end):
    """기대 글 자리 x → 추출 창 자리. 끝(x == end)은 꼬리 삽입(표 뒤 글)을 넣지 않는다."""
    if x >= end:
        last = 0
        for tag, i1, i2, j1, j2 in ops:
            if tag != "insert":
                last = j2
        return last
    for tag, i1, i2, j1, j2 in ops:
        if i1 <= x < i2:
            if tag == "equal":
                return j1 + (x - i1)
            return j1 + min(x - i1, j2 - j1)
    return None


def _align(table, sq_text, sq_idx, n_from):
    """표 하나를 맞춘다 → (표 시작·끝·칸 시작 목록 — 모두 공백 뺀 글 자리) 또는 None."""
    e_parts, starts = [], []
    pos = 0
    for c in table["cells"]:
        starts.append(pos)
        s = "".join(_squeeze(p)[0] for p in c["paras"])
        e_parts.append(s)
        pos += len(s)
    E = "".join(e_parts)
    if len(E) < _MIN_TABLE:
        return None

    # 자리 찾기 — 표 첫머리, 안 되면 뒤 칸들의 첫머리로(앞 칸 글이 추출과 조금 달라도 찾게)
    tries = [0] + [starts[i] for i in range(1, len(starts)) if e_parts[i]][:6]
    for off in tries:
        key = E[off:off + _ANCHOR]
        if len(key) < min(_ANCHOR, 4) and len(key) < len(E):
            continue
        at = sq_text.find(key, n_from)
        guard = 0
        while at >= 0 and guard < 40:
            guard += 1
            base = at - off
            if base >= n_from and sq_text.startswith(E, base):
                return base, base + len(E), [base + s for s in starts]
            got = _fuzzy(E, starts, e_parts, sq_text, max(n_from, base - 16), base,
                         [c.get("nested", "") for c in table["cells"]])
            if got:
                return got
            at = sq_text.find(key, at + 1)
    return None


def _fuzzy(E, starts, e_parts, sq_text, lo, base, nested):
    extras = [len(n) for n in nested]
    extra = sum(extras)
    if len(E) + extra > _FUZZY_MAX:
        return None
    # 창은 넉넉히 — 추출에는 파일 칸 글에 없는 글(메모·자동 번호·글상자)이 끼어 있을 수 있다.
    #   끝을 지나친 글은 채택 조건(표 글자 90%·칸마다 60%가 순서대로 맞음)과 끝 자리 규칙이 걸러 낸다.
    hi = min(len(sq_text), base + int((len(E) + extra) * 1.5) + 200)
    W = sq_text[lo:hi]
    sm = difflib.SequenceMatcher(None, E, W, autojunk=False)
    ops = sm.get_opcodes()
    eq = [(i1, i2) for tag, i1, i2, _j1, _j2 in ops if tag == "equal"]
    if sum(i2 - i1 for i1, i2 in eq) < _FUZZY_TABLE * len(E):
        return None
    for k, part in enumerate(e_parts):
        if len(part) < 4:
            continue
        a, b = starts[k], starts[k] + len(part)
        hit = sum(max(0, min(b, i2) - max(a, i1)) for i1, i2 in eq)
        if hit < _FUZZY_CELL * len(part):
            return None
    end = len(E)
    cs = []
    for k, x in enumerate(starts):
        v = _map_point(ops, x, end)
        if v is None:
            return None
        cs.append(v)
    t_end = _map_point(ops, end, end)
    if t_end is None:
        return None
    # 칸에 박힌 글(중첩 표·각주·글상자) — 추출에서 그 글을 직접 찾아 **그 칸 안**에 들게 경계를 민다.
    #   첫 문단에 박힌 중첩 표가 앞 칸으로, 칸 끝에 박힌 글이 뒤 칸으로 넘어가지 않게 한다(실측: 빈 문단에
    #   글상자만 둔 칸의 글이 다음 칸 머리로 갔다). 못 찾으면 경계는 그대로(글은 이웃 칸에 보일 뿐 사라지지 않는다).
    n = len(cs)
    for k in range(n):
        nk = nested[k]
        if len(nk) < 2:
            continue
        lo_k = cs[k - 1] if k else 0
        own_end = _map_point(ops, starts[k] + len(e_parts[k]), end) if e_parts[k] else cs[k]
        hi_k = min(len(W), (own_end if own_end is not None else cs[k]) + len(nk) + 32)
        q = W.find(nk[:16], lo_k, hi_k)
        if q < 0:
            continue
        cs[k] = min(cs[k], q)
        stop = q + len(nk) if W.startswith(nk, q) else q + min(16, len(nk))
        if k + 1 < n:
            cs[k + 1] = max(cs[k + 1], stop)
        else:
            t_end = max(t_end, stop)
    for k in range(n - 2, -1, -1):          # 빈 칸은 다음 칸과 같은 경계(빈 구간) — 순서 보장
        if cs[k] > cs[k + 1]:
            cs[k] = cs[k + 1]
    t_end = max(t_end, cs[-1])
    t_start = cs[0]
    if t_end <= t_start:
        return None
    return lo + t_start, lo + t_end, [lo + v for v in cs]


def locate_tables(tables, full_text):
    """표 목록 → full_text 위의 표 배치(시작 오프셋 순).

    각 항목: {"start", "end", "rows", "cols", "ti"(파일 표 순번),
              "cells": [{"r","c","rs","cs","start","end"}, …]}
    · 칸 구간은 [start, end)를 빈틈없이 나눈다(칸 순서 = 파일 저장 순서 = 추출 순서).
    · start는 표 첫 글자, end는 표 마지막 글자 뒤 — 표 앞뒤 줄바꿈은 표 밖이다.
    """
    if not tables or not full_text:
        return []
    sq_text, sq_idx = _squeeze(full_text)
    placed, n_cur = [], 0
    for ti, t in enumerate(tables):
        if len(t["cells"]) > _MAX_CELLS or not _grid_ok(t):
            continue
        got = _align(t, sq_text, sq_idx, n_cur)
        if got is None and n_cur:
            got = _align(t, sq_text, sq_idx, 0)       # 추출 순서가 다른 표(머리말·글상자 속)
            if got and any(not (got[1] <= p[1] or got[0] >= p[2]) for p in placed):
                got = None
        if got is None:
            continue
        s, e, cs = got
        if s >= e:
            continue
        if any(not (e <= p[1] or s >= p[2]) for p in placed):
            continue
        placed.append((ti, s, e, cs))
        if s >= n_cur:
            n_cur = e
    out = []
    for ti, s, e, cs in sorted(placed, key=lambda x: x[1]):
        t = tables[ti]
        raw_s = sq_idx[s]
        raw_e = sq_idx[e - 1] + 1
        bounds = []
        for v in cs:
            v = min(max(v, s), e)
            bounds.append(raw_e if v >= e else sq_idx[v])
        bounds[0] = raw_s
        cells = []
        for k, c in enumerate(t["cells"]):
            a = bounds[k]
            b = bounds[k + 1] if k + 1 < len(bounds) else raw_e
            if b < a:
                cells = None
                break
            cells.append({"r": c["r"], "c": c["c"], "rs": c["rs"], "cs": c["cs"],
                          "start": a, "end": b})
        if cells is None:
            continue
        out.append({"start": raw_s, "end": raw_e, "rows": t["rows"], "cols": t["cols"],
                    "cells": cells, "ti": ti})
    return out


def table_layout(path, full_text):
    """원고 파일 + 추출 글 → 검토 화면 표 배치. 어떤 실패도 빈 목록(예전처럼 줄 글)."""
    try:
        return locate_tables(read_tables(path), full_text)
    except Exception:
        return []
