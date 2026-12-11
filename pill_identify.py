"""
② pill-identify 핵심 로직 (MCP 서버로 감싸기 전 단계: 로컬에서 먼저 검증)

입력 : 에이전트가 뽑은 drugs 목록 [{name, name_status, ingredient, strength, ...}]
출력 : 약마다 {status: confirmed | ambiguous | not_found, chosen, candidates[], reason}

사용법
  export DATA_GO_KR_KEY="Decoding 키"
  python pill_identify.py                  # 내장 테스트 이름 12개로 실제 조회
  python pill_identify.py 씨프로바이정250밀리그람 휘록소정   # 이름 직접 지정
  python test_pill_identify.py             # 네트워크 없이 정규화/점수 테스트
"""
import json, os, re, sys, unicodedata
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher

import requests

KEY = os.environ.get("DATA_GO_KR_KEY")
PERMIT_LIST = "https://apis.data.go.kr/1471000/DrugPrdtPrmsnInfoService08/getDrugPrdtPrmsnInq08"
PERMIT_MCPN = "https://apis.data.go.kr/1471000/DrugPrdtPrmsnInfoService08/getDrugPrdtMcpnDtlInq08"

# 제형 접미어: 긴 것부터 매칭해야 '서방정'이 '정'에 먹히지 않는다
FORMS = ["장용성필름코팅정", "서방성필름코팅정", "필름코팅정", "장용정", "서방정", "서방캡슐", "연질캡슐",
         "경질캡슐", "당의정", "츄어블정", "구강붕해정", "캡슐", "시럽", "현탁액", "산", "정"]
UNIT_MAP = [("밀리그램", "mg"), ("밀리그람", "mg"), ("마이크로그램", "mcg"), ("마이크로그람", "mcg"),
            ("㎎", "mg"), ("㎍", "mcg"), ("그램", "g"), ("그람", "g")]


# ───────────────────────── 이름 정규화 ─────────────────────────
def normalize(name: str) -> str:
    """비교용 문자열: 표시문구/공백/괄호 제거, 단위 통일, 소문자."""
    s = unicodedata.normalize("NFKC", name or "")
    s = re.sub(r"\((잘림|불확실)\)|…|\.{3}", "", s)
    s = s.lower()
    for a, b in UNIT_MAP:
        s = s.replace(a, b)
    s = re.sub(r"\s+", "", s)
    return s


def parse_name(name: str) -> dict:
    """'씨프로바이정250밀리그람' -> base='씨프로바이', form='정', strengths=['250mg']
       '슈가메트서방정5/100'   -> base='슈가메트', form='서방정', numbers=['5','100']"""
    s = normalize(name)
    paren = re.findall(r"\(([^)]*)\)", s)          # 괄호 안(성분명 등)
    s_nop = re.sub(r"\([^)]*\)", "", s)
    m = re.search(r"\d", s_nop)
    head = s_nop[: m.start()] if m else s_nop
    tail = s_nop[m.start():] if m else ""
    form = ""
    for f in FORMS:
        if head.endswith(f):
            form, head = f, head[: -len(f)]
            break
    strengths = re.findall(r"\d+(?:\.\d+)?(?:mg|mcg|g)", tail)
    numbers = re.findall(r"\d+(?:\.\d+)?", tail)
    return {"base": head, "form": form, "strengths": strengths, "numbers": numbers, "paren": paren}


# ───────────────────────── 점수 ─────────────────────────
def _nfd(s: str) -> str:
    return unicodedata.normalize("NFD", s)      # 한글 음절 -> 자모 (짓/짇 같은 받침 오타를 가깝게 본다)


def score(query: dict, cand_name: str, truncated: bool = False, ingredient: str = "") -> float:
    """0~1. 자모 단위 이름 유사도가 중심. 함량/제형/성분이 맞으면 가산, 어긋나면 감점."""
    c = parse_name(cand_name)
    q = query
    if not q["base"] or not c["base"]:
        return 0.0
    sim = SequenceMatcher(None, _nfd(q["base"]), _nfd(c["base"])).ratio()
    sc = sim * 0.7
    if q["base"] == c["base"]:
        sc += 0.1
    # 함량
    if q["strengths"]:
        sc += 0.15 if set(q["strengths"]) & set(c["strengths"]) else -0.1
    elif q["numbers"]:   # '5/100' 같은 복합 함량표기: 문자열 포함이 아니라 숫자 단위로 비교
        qn, cn = "/".join(q["numbers"]), "/".join(c["numbers"])
        hit = cn.startswith(qn) if truncated else qn == cn
        sc += 0.15 if hit else -0.05
    else:
        sc += 0.05
    # 제형
    if q["form"]:
        sc += 0.05 if q["form"] == c["form"] else (0.02 if c["form"].endswith(q["form"]) else -0.1)
    # 성분(사진에서 읽은 한글 성분명이 후보 이름 괄호 안에 있으면 가산)
    if ingredient:
        cn_full = normalize(cand_name)
        toks = [t for t in re.split(r"[,/ ]+", normalize(ingredient)) if len(t) >= 3]
        if any(t[:5] in cn_full for t in toks):
            sc += 0.15
    return max(0.0, min(1.0, sc))


# ───────────────────────── API ─────────────────────────
CALLS = {"n": 0}


def _get(url, params):
    CALLS["n"] += 1
    q = {"serviceKey": KEY, "pageNo": 1, "numOfRows": 100, "type": "json", **params}
    r = requests.get(url, params=q, timeout=15)
    r.raise_for_status()
    body = r.json().get("body", {}) or {}
    items = body.get("items") or []
    if isinstance(items, dict):
        items = items.get("item", [])
    if isinstance(items, dict):
        items = [items]
    rows = [{k.strip(): v for k, v in it.items()} for it in items]
    for r in rows:                      # 이름 끝/중간의 줄바꿈 제거
        for k in ("ITEM_NAME", "ENTP_NAME"):
            if isinstance(r.get(k), str):
                r[k] = re.sub(r"[\r\n]+", "", r[k]).strip()
    return rows


def search_permit(base: str, max_calls: int = 12) -> list:
    """이름 검색(API는 부분 일치). OCR 오류 대비: 긴 조각부터 짧은 조각까지, 앞/가운데/뒤 조각 모두 시도."""
    seen, out, calls = set(), [], 0
    n = len(base)
    for L in range(n, 1, -1):
        for start in range(0, n - L + 1):
            if calls >= max_calls:
                return out
            calls += 1
            try:
                rows = _get(PERMIT_LIST, {"item_name": base[start:start + L]})
            except Exception:
                rows = []
            for r in rows:
                code = r.get("PRDLST_STDR_CODE") or r.get("ITEM_SEQ")
                if code and code not in seen:
                    seen.add(code)
                    out.append(r)
            if any(parse_name(r.get("ITEM_NAME") or "")["base"] == base for r in rows):
                return out         # 이름이 정확히 같은 품목을 찾았으면 충분
        if len(out) >= 8:      # 충분히 모였으면 더 짧은 조각은 시도하지 않음
            break
    return out


def usable(row: dict) -> bool:
    """수출용만 제외. 취하/취소 품목은 지우지 않고 표시해서 남긴다(오래된 처방전 대비)."""
    return "수출용" not in (row.get("ITEM_NAME") or "")



_UNIT = r"(?:밀리그램|밀리그람|마이크로그램|마이크로그람|그램|그람|mg|mcg|g|㎎|㎍)"


def _ingredient_of(name: str) -> str:
    """이름 괄호 안의 성분명(수출명 표기는 제외)."""
    ps = [p for p in parse_name(name)["paren"] if p and not p.startswith("수출명")]
    return ps[0] if ps else ""


def fam_key(name: str) -> tuple:
    """같은 제품(이름·제형·성분이 같고 함량이나 제조사만 다른 것)을 묶는 열쇠."""
    c = parse_name(name)
    return (c["base"], c["form"], _ingredient_of(name))


def _is_exact(q: dict, name: str) -> bool:
    """입력 이름이 후보 이름과 (괄호 안 성분명을 빼고) 이름·제형·함량이 어긋나지 않게 완전히 같은가."""
    c = parse_name(name)
    if not q["base"] or c["base"] != q["base"] or c["form"] != q["form"]:
        return False
    if q["strengths"] and not (set(q["strengths"]) & set(c["strengths"])):
        return False
    if q["numbers"] and c["numbers"][: len(q["numbers"])] != q["numbers"]:
        return False
    return True


def _company_alias(q_base: str, name: str, entp: str):
    """'동화록소닌정'처럼 제조사 이름이 앞에 붙은 제품명 -> 제조사 접두를 뗀 이름(제조사명에 그 접두가 있을 때만)."""
    c = parse_name(name)
    b = c["base"]
    if len(b) >= len(q_base) + 2 and b.endswith(q_base):
        prefix = b[: -len(q_base)]
        if prefix in normalize(entp or "") and prefix in normalize(name):
            return prefix, normalize(name).replace(prefix, "", 1)
    return None


def _strength_labels(names: list) -> list:
    out = []
    for n in names:
        m = re.search(r"\d[\d./]*\s*" + _UNIT + r"?(?=\(|$)", re.sub(r"\s+", "", n))
        out.append(m.group(0) if m else "")
    return out


def _family_label(name: str) -> str:
    """'리피토정10밀리그램(아토르바스타틴칼슘삼수화물)' -> '리피토정(아토르바스타틴칼슘삼수화물)'"""
    return re.sub(r"\d[\d./]*\s*" + _UNIT + r"?(?=\(|$)", "", re.sub(r"\s+", "", name))


def _cand(row, sc):
    st = row.get("CANCEL_NAME")
    return {"item_seq": row.get("PRDLST_STDR_CODE") or row.get("ITEM_SEQ"), "item_name": row.get("ITEM_NAME"),
            "entp_name": row.get("ENTP_NAME"), "kind": row.get("SPCLTY_PBLC"),
            "cancel_status": st or "정상", "score": round(sc, 3)}


# ───────────────────────── 식별 ─────────────────────────

def _decide_by_name(all_cands: list, q: dict):
    """점수 격차가 작아도, 이름이 사실상 하나의 제품을 가리키면 확정한다.
    (1) 입력과 이름·제형이 완전히 같은 후보들이 모두 같은 제품(성분 같음)이면 확정. 함량만 다른 여러 개면 '제품 확정, 함량 미확정'.
    (2) 제형 표기만 다른 경우('정' ↔ '필름코팅정')도, 같은 제품 묶음이 하나뿐이고 다른 후보와 격차가 크면 확정(근사로 표시).
    성분이 다르거나 후보 묶음이 둘 이상이면 확정하지 않는다. 반환: (대표 후보, 이유, family 정보 또는 None)"""
    top = all_cands[0]
    if top["score"] < 0.8:
        return None, "", None
    exact = [c for c in all_cands if c["_exact"]]
    if exact and top["_exact"]:
        keys = {fam_key(c["item_name"]) for c in exact}
        if len(keys) == 1:
            return _pack(exact, "이름 완전 일치" if len(exact) == 1 else "이름 일치, 함량 미확정", q)
        return None, "", None
    fam = [c for c in all_cands if fam_key(c["item_name"]) == fam_key(top["item_name"])]
    rest = [c for c in all_cands if c not in fam]
    rest_best = max((c["score"] for c in rest), default=0.0)
    ptop = parse_name(top["item_name"])
    if q["form"] and ptop["base"] == q["base"] and ptop["form"].endswith(q["form"]) and top["score"] - rest_best >= 0.1:
        return _pack(fam, "근사 일치(제형 표기 차이: 입력 '%s' ↔ 허가 '%s') - 화면에서 이름 대조 권장" % (q["form"], ptop["form"]), q)
    return None, "", None


def _pack(group: list, why: str, q: dict):
    group = sorted(group, key=lambda c: (c["item_name"] or "", str(c["item_seq"])))
    rep = group[0]
    alias = next((c["_alias"] for c in group if c.get("_alias")), None)
    if alias:
        why = "근사 일치(제조사 '%s'가 앞에 붙은 이름) - 화면에서 이름 대조 권장" % alias
    if len(group) == 1:
        return rep, why, None
    names = [c["item_name"] for c in group]
    return rep, why, {"label": _family_label(rep["item_name"]), "strengths": _strength_labels(names),
                      "variants": [{"item_seq": c["item_seq"], "item_name": c["item_name"]} for c in group[:12]]}

def identify_one(drug: dict, rows=None) -> dict:
    raw = drug.get("name", "")
    status_in = drug.get("name_status", "확실")
    truncated = status_in == "잘림"
    ingredient = drug.get("ingredient", "") or ""
    ingredient = "" if ingredient in ("불명", "") else re.sub(r"\([^)]*\)", "", ingredient)   # "(성분명 뒷부분 잘림)" 같은 메모 제거
    res = {"input": raw, "input_status": status_in}

    seq = str(drug.get("item_seq") or "").strip()      # 복용목록 요약에서 가져온 품목코드: 다시 찾지 않는다
    if re.fullmatch(r"\d{9}", seq):
        return {**res, "status": "confirmed", "candidates": [], "reason": "복용목록 요약의 품목코드 사용",
                "chosen": {"item_seq": seq, "item_name": raw, "entp_name": None, "kind": None,
                           "cancel_status": "미확인", "score": 1.0}}

    alts = [a.strip() for a in re.split(r"[,/]", drug.get("alt_names", "") or "") if a.strip()]
    variants = [raw] + [a for a in alts if normalize(a) != normalize(raw)][:3]
    qs = [parse_name(v) for v in variants]
    q = qs[0]
    if len(q["base"]) < 2:
        return {**res, "status": "not_found", "reason": "이름이 너무 짧음", "candidates": []}
    if rows is None:
        rows, seen = [], set()
        for i, qq in enumerate(qs):
            if len(qq["base"]) < 2:
                continue
            for r in search_permit(qq["base"], 12 if i == 0 else 6):
                code = r.get("PRDLST_STDR_CODE") or r.get("ITEM_SEQ")
                if code and code not in seen:
                    seen.add(code)
                    rows.append(r)
    rows = [r for r in rows if usable(r)]
    cands = []
    for r in rows:
        nm = r.get("ITEM_NAME") or ""
        alias = _company_alias(q["base"], nm, r.get("ENTP_NAME"))
        nm_eff = alias[1] if alias else nm          # 제조사 접두를 뗀 이름으로 점수를 매긴다
        s0 = score(q, nm_eff, truncated, ingredient) - (0.03 if alias else 0.0)
        s_alt = max((score(qq, nm_eff, False, ingredient) for qq in qs[1:]), default=0.0)
        sc = max(s0, s_alt)
        if r.get("CANCEL_NAME") not in (None, "", "정상"):
            sc = max(0.0, sc - 0.05)
        c = _cand(r, sc)
        c["via_alt_name"] = s_alt > s0
        c["_exact"] = _is_exact(q, nm_eff) and not (s_alt > s0)
        c["_alias"] = alias[0] if alias else None
        cands.append(c)
    cands.sort(key=lambda c: -c["score"])
    all_cands = cands
    cands = [{k: v for k, v in c.items() if not k.startswith("_")} for c in all_cands[:5]]
    if not cands:
        return {**res, "status": "not_found", "reason": "허가정보에서 후보 없음", "candidates": []}
    top, second = cands[0], (cands[1]["score"] if len(cands) > 1 else 0.0)

    chosen, why, family = None, "", None
    if top["via_alt_name"]:       # 대체 읽기로 찾은 후보는 자동 확정하지 않는다
        why = "대체 읽기로 찾은 후보 - 사용자 확인 필요"
    elif truncated:               # 잘린 이름: 접두가 일치하는 후보가 정확히 하나일 때만 확정
        qn = normalize(raw)
        pref = [c for c in cands if normalize(c["item_name"]).startswith(qn)]
        if len(pref) == 1:
            chosen, why = pref[0], "잘린 이름과 접두가 일치하는 후보가 1개"
    elif status_in == "확실":
        if top["score"] >= 0.9 and top["score"] - second >= 0.08:
            chosen, why = top, "이름 일치, 후보 1개 우세"
        elif top["score"] >= 0.85 and top["score"] - second >= 0.2:
            chosen, why = top, "근사 일치(글자 1~2개 차이), 다른 후보와 격차 큼 - 화면에서 이름 대조 권장"
        else:
            chosen, why, family = _decide_by_name(all_cands, q)
    else:                         # 불확실: 더 엄격
        if top["score"] >= 0.95 and top["score"] - second >= 0.15:
            chosen, why = top, "불확실 이름이지만 거의 정확히 일치"
    if chosen:
        chosen = {k: v for k, v in chosen.items() if not k.startswith("_")}
        out = {**res, "status": "confirmed", "chosen": chosen, "candidates": cands, "reason": why}
        if family:
            out["family"] = family
        if chosen["cancel_status"] != "정상":
            out["warnings"] = [f"허가 상태: {chosen['cancel_status']} (DUR 정보가 없을 수 있음)"]
        return out
    if not why:
        why = "입력 이름 불확실" if status_in == "불확실" else ("잘린 이름과 접두가 맞는 후보가 없거나 여럿" if truncated
                                                              else "후보 점수가 낮거나 비슷한 후보가 여럿")
    return {**res, "status": "ambiguous", "chosen": None, "candidates": cands, "reason": why}


def identify(drugs: list) -> list:
    with ThreadPoolExecutor(max_workers=4) as ex:
        return list(ex.map(identify_one, drugs))


SAMPLE = [  # (이름, name_status, 성분) - 사진 1(2016) + 사진 3 에서 나온 값
    ("씨프로바이정250밀리그램", "불확실", ""), ("휘록소정", "불확실", ""), ("라니도정", "불확실", ""),
    ("부스코판당의정", "확실", ""), ("알마겔정", "확실", "알마게이트"),
    ("슈가메트서방정5/100", "잘림", "에보글립틴타르타르산염, 메트포르민염산염"),
    ("듀비메트서방정0.5/10", "잘림", "로베글리타존황산염, 메트포르민염산염"),
    ("경동아스피린장용정", "확실", "아스피린"), ("리피토정10mg", "확실", "아토르바스타틴칼슘삼수화물"),
    ("애니코프캡슐300mg", "확실", "테오브로민"), ("다이크로짓정", "확실", "히드로클로로티아지드"),
    ("소론도정", "확실", "프레드니솔론"),
]

if __name__ == "__main__":
    if not KEY:
        sys.exit("환경변수 DATA_GO_KR_KEY가 없습니다.")
    if len(sys.argv) > 2 and sys.argv[1] == "--raw":      # 검색 결과 원본(취하 여부 확인용)
        for nm in sys.argv[2:]:
            print(f"== {nm}")
            for r in _get(PERMIT_LIST, {"item_name": nm}):
                print(f"  {r.get('PRDLST_STDR_CODE')} | {r.get('ITEM_NAME')} | {r.get('CANCEL_NAME')} | {r.get('CANCEL_DATE')}")
        sys.exit()
    if len(sys.argv) < 2:
        drugs = [{"name": n, "name_status": s, "ingredient": i} for n, s, i in SAMPLE]
    else:
        drugs = [{"name": n, "name_status": "확실"} for n in sys.argv[1:]]
    out = identify(drugs)
    json.dump(out, open("identify_result.json", "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    for r in out:
        best = r["candidates"][0] if r["candidates"] else None
        pick = r.get("chosen") or best
        print(f"[{r['status']:9}] {r['input']}  ->  " + (f"{pick['item_name']} ({pick['item_seq']}, {pick['score']}, {pick['cancel_status']})" if pick else "-")
              + f"   # {r['reason']}")
        if r.get("family"):
            print(f"            같은 제품 {len(r['family']['variants'])}종(함량 미확정): " + ", ".join(s for s in r["family"]["strengths"] if s))
        if r["status"] != "confirmed":
            for c in r["candidates"]:
                print(f"            후보 {c['item_seq']} | {c['item_name']} | {c['entp_name']} | {c['score']}")
    print(f"API 호출 {CALLS['n']}회")
