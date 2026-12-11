"""
에이전트 A(추출) 출력 JSON -> 복약 프로필 보고서 (서버가 하나의 도구로 제공할 함수)

하는 일
  식별(②) -> 상세/주성분/첨가제(③) -> 복용 기간·중복·다약제 계산 -> 허가 문서 문구(신장/간/수유/임신/소아/고령자)
  -> 알레르기 문자열 대조 -> 영양제 문구 일치 -> 다음에 붙여넣을 '복용목록 요약'
하지 않는 일(범위 밖): 소아 용량 판정, 체중 기반 용량, 신장 수치별 용량 조정, 영양제 상호작용 '판정'

사용법 (PowerShell)
  $env:DATA_GO_KR_KEY = "Decoding 키"
  python report.py agent_two_photos.json            # 에이전트 A 출력 JSON 파일 -> report_result.json
  python report.py agent_with_text.json 2020-02-08   # 기준일(as_of) 지정: 그 날짜에 복용 중인지 계산
"""
import copy, datetime, json, re, sys, time
from concurrent.futures import ThreadPoolExecutor

from label_text import DEFAULT_KW, condition_notes, find_interactions, label_topics
from med_profile import _num, build_person, core_name, fetch_one
from pill_identify import CALLS, identify_one, normalize

SCOPE_NOTE = ["소아 용량 판정·체중 기반 용량 계산은 지원하지 않습니다 (허가 문서 문구와 링크만 제공)",
              "신장·간 수치에 따른 용량 조정은 지원하지 않습니다 (해당 환자 주의 문구만 제공)",
              "영양제는 복용 중인 약의 허가 문서(사용상 주의사항 '상호작용' 항목)에 같은 성분 문구가 있는지만 대조합니다. 문구가 없다고 안전하다는 뜻은 아닙니다",
              "신장·간 외의 기저질환(통풍, 당뇨 등)은 입력한 병명 단어가 허가 문서의 금기·주의 문단에 적혀 있는지 문자열로 찾아 인용합니다. 찾지 못했다고 안전하다는 뜻은 아닙니다"]
SYN = {"철": "철분", "헴철": "철분", "푸마르산철": "철분", "오메가3": "오메가", "오메가-3": "오메가", "비타민d": "비타민", "비타민c": "비타민",
       "비타민k": "비타민", "종합비타민": "비타민", "유산균": "프로바이오", "프로바이오틱스": "프로바이오", "은행": "은행잎", "마그네슘": "마그네슘"}


def _fmt(x):
    if x is None:
        return "?"
    return f"{x:g}" if isinstance(x, (int, float)) else str(x)


def _date(s):
    try:
        return datetime.date.fromisoformat(str(s).strip())
    except (ValueError, TypeError):
        return None


def _yn(v):
    return {"예": True, "아니오": False}.get(v)


HEALTH_KEYS = ("pregnant", "breastfeeding", "conditions", "allergies")


def normalize_agent(a: dict) -> dict:
    """에이전트 A 출력에서 건강 정보를 읽는다. 새 형식 patient_health{pregnant, breastfeeding, conditions, allergies}가 있으면
    그것을 우선하고, 없으면 예전의 최상위 키 4개를 그대로 쓴다(두 형식 모두 지원)."""
    h = a.get("patient_health")
    if not isinstance(h, dict):
        return a
    b = dict(a)
    for k in HEALTH_KEYS:
        if k in h:
            b[k] = h[k]
    return b


def person_from_agent(a: dict, today: datetime.date):
    age = int(a.get("patient_age") or 0) or None
    by = int(a.get("patient_birth_year") or 0) or None
    sex = a.get("patient_sex") or "불명"
    p = build_person({"age": age, "birth_year": by, "sex": sex, "pregnant": _yn(a.get("pregnant"))}, today)
    p["breastfeeding"] = _yn(a.get("breastfeeding"))
    warn = []
    if age and by and abs((today.year - by) - age) > 2:
        warn.append(f"입력한 나이({age}세)와 출생연도({by}년생)가 맞지 않습니다. 같은 사람의 정보인지 확인하세요.")
    if a.get("identity_conflict") == "예":
        warn.append("사진끼리 또는 사진과 입력 정보의 성별·나이가 달라 다른 사람의 처방이 섞였을 수 있습니다. 한 번에 한 사람의 처방만 점검하세요.")
    if p["sex"] == "남" and p.get("pregnant"):
        warn.append("성별 '남'과 임신 정보가 함께 있습니다. 입력을 확인하세요.")
    return p, warn


def course_of(entry: dict, as_of: datetime.date) -> dict:
    start, days = _date(entry["dose"].get("dispensed_date")), entry["dose"].get("days")
    end = start + datetime.timedelta(days=int(days) - 1) if start and days else None
    if start and end:
        status = "종료(과거 처방)" if end < as_of else ("예정" if start > as_of else "복용 중")
    else:
        status = "기간 불명"
    return {"start": start.isoformat() if start else None, "end": end.isoformat() if end else None, "status": status}


def merge_registrations(entries: list) -> tuple:
    """같은 품목 + 같은 조제일 + 같은 일수 = 같은 처방을 두 번 올린 것(중복 등록) -> 하나로 합친다."""
    seen, out, warn = {}, [], []
    for e in entries:
        key = (e["item_seq"], e["dose"].get("dispensed_date"), e["dose"].get("days"))
        if e["dose"].get("dispensed_date") and key in seen:
            seen[key]["sources"].append(e["source_label"])
            warn.append(f"'{e['item_name']}'은 같은 조제일·일수로 중복 등록되어 하나로 합쳤습니다({', '.join(seen[key]['sources'])}).")
            continue
        e["sources"] = [e["source_label"]]
        seen[key] = e
        out.append(e)
    return out, warn


def overlap_days(c1, c2):
    if not (c1["start"] and c1["end"] and c2["start"] and c2["end"]):
        return None
    s, e = max(c1["start"], c2["start"]), min(c1["end"], c2["end"])
    return max(0, (_date(e) - _date(s)).days + 1)


def find_duplicates2(entries: list) -> list:
    """같은 성분이 둘 이상의 복용 기록에 있을 때, 기간이 겹치는지(실제 중복 복용) 구분한다."""
    by = {}
    for e in entries:
        seen = set()
        for ing in e["ingredients"]:
            key = core_name(ing.get("name"))
            if not key or key in seen:
                continue
            seen.add(key)
            by.setdefault(key, []).append((e, ing))
    out = []
    for key, lst in by.items():
        if len(lst) < 2:
            continue
        ods = [overlap_days(a[0]["course"], b[0]["course"]) for i, a in enumerate(lst) for b in lst[i + 1:]]
        if any(o for o in ods if o):
            status, od = "기간 겹침 - 실제 중복 복용 가능성", max(o for o in ods if o)
        elif all(o == 0 for o in ods):
            status, od = "기간 겹치지 않음 - 재처방·교체로 보임", 0
        else:
            status, od = "복용 기간 불명 - 확인 필요", None
        out.append({"ingredient": key, "same_drug": len({a[0]["item_seq"] for a in lst}) == 1, "status": status, "overlap_days": od,
                    "items": [{"name": a[0]["item_name"], "item_seq": a[0]["item_seq"], "source": a[0]["source_label"],
                               "start": a[0]["course"]["start"], "end": a[0]["course"]["end"]} for a in lst]})
    return out


def match_allergies(meds: list, terms: list) -> list:
    """알레르기 입력과 주성분/첨가제/제품명을 문자열로 대조. 계열 교차반응은 여기서 판단하지 않는다."""
    res = []
    for t in terms or []:
        tn, tc = normalize(t), core_name(t)
        if len(tc) < 2:
            continue
        for m in meds:
            groups = (("주성분", [i["name"] for i in m["ingredients"]]), ("첨가제", [a["name"] for a in m.get("additives", [])]),
                      ("제품명", [m["item_name"]]))
            for where, names in groups:
                for n in names:
                    if n and (tc in normalize(n) or core_name(n) in tn):
                        res.append({"term": t, "item": m["item_name"], "where": where, "matched": n})
    return res


def supplement_keywords(s: dict) -> list:
    text = normalize(f"{s.get('name', '')} {s.get('ingredient', '')}")
    kws = [kw for kw in DEFAULT_KW if kw in text]
    kws += [v for k, v in SYN.items() if k in text and v not in kws]
    return kws


_KIDNEY = ("신장", "신부전", "콩팥", "투석", "신증")
_LIVER = ("간장", "간경", "간염", "간부전", "간기능", "간 기능", "간질환", "간 질환", "지방간", "간암")   # '간질'(뇌전증)과 겹치지 않게 구체적인 말만 쓴다


# 병명 → 허가문서에서 함께 찾을 말. 여기에 없는 병명은 입력한 말 자체(끝의 '환자·질환·병' 제거)로 찾는다.
COND_SYN = {"통풍": ["통풍", "고요산"], "당뇨": ["당뇨"], "고혈압": ["고혈압"], "저혈압": ["저혈압"], "녹내장": ["녹내장"],
            "전립선": ["전립선", "전립샘", "배뇨"], "궤양": ["궤양"], "천식": ["천식", "기관지경련"], "심부전": ["심부전", "울혈"],
            "뇌전증": ["뇌전증", "간질", "경련"], "경련": ["뇌전증", "간질", "경련"], "갑상선": ["갑상선"], "우울": ["우울"],
            "빈혈": ["빈혈"], "골다공": ["골다공"], "협심증": ["협심증", "심근경색"], "심근경색": ["협심증", "심근경색"], "부정맥": ["부정맥"]}
_COND_SUFFIX = ("환자", "질환", "병력", "병", "증")


def condition_keywords(cond: str) -> list:
    s = re.sub(r"\s+", "", cond or "")
    for k, v in COND_SYN.items():
        if k in s:
            return v
    for _ in range(3):
        for suf in _COND_SUFFIX:
            if s.endswith(suf) and len(s) > len(suf):
                s = s[: -len(suf)]
                break
    return [s] if len(s) >= 2 else []


def other_conditions(conditions: list) -> tuple:
    """신장·간(주제로 따로 처리) 외의 질환 -> ({'질환:통풍': [찾을 말]}, [찾을 말을 못 만든 질환])"""
    found, unchecked = {}, []
    for c in conditions or []:
        if any(k in c for k in _KIDNEY + _LIVER):
            continue
        kws = condition_keywords(c)
        if kws:
            found[f"질환:{c.strip()}"] = kws
        else:
            unchecked.append(c)
    return found, unchecked


def relevant_topics(person: dict, conditions: list) -> list:
    """사용자가 입력한 정보에 해당하는 허가문서 주제만 고른다(질환 체크 → 해당 주의사항만, 나머지는 생략).
    임신/수유/소아/고령자는 '모르는 경우'도 포함해서 놓치지 않게 한다. 질환은 입력된 경우에만 포함한다."""
    text = " ".join(conditions or [])
    age, sex = person.get("age"), person.get("sex")
    fertile = sex != "남" and (age is None or 12 <= age <= 55)
    out = []
    if any(k in text for k in _KIDNEY): out.append("신장")
    if any(k in text for k in _LIVER): out.append("간")
    if person.get("pregnant") is True or (person.get("pregnant") is None and fertile): out.append("임신")
    if person.get("breastfeeding") is True or (person.get("breastfeeding") is None and fertile): out.append("수유")
    if age is None or age < 18: out.append("소아")
    if age is None or age >= 65: out.append("고령자")
    return out


def _timed(identify, deadline):
    """시작이 늦어진 약은 건너뛰고 '미식별(시간 초과)'로 돌려준다. 전체가 30초 제한에 걸려 통째로 실패하는 것보다 낫다."""
    def run(d):
        if time.time() > deadline:
            return {"status": "unresolved", "input": d.get("name"), "input_status": d.get("name_status"), "candidates": [], "chosen": None,
                    "reason": "처리 시간이 길어져 이 약은 건너뛰었습니다. 다시 시도하거나 약 이름을 직접 입력해 주세요."}
        return identify(d)
    return run


def build_report(agent: dict, as_of=None, today=None, identify=identify_one, fetch=fetch_one, budget_s: float = 20.0) -> dict:
    today = today or datetime.date.today()
    as_of = as_of or today
    agent = normalize_agent(agent)
    person, warnings = person_from_agent(agent, today)
    drugs = agent.get("drugs") or []
    meds_in = [d for d in drugs if d.get("category_guess") != "영양제"]
    supps_in = [d for d in drugs if d.get("category_guess") == "영양제"]

    deadline = time.time() + budget_s
    with ThreadPoolExecutor(max_workers=8) as ex:
        ident = list(ex.map(_timed(identify, deadline), meds_in))
    conf = [(d, r) for d, r in zip(meds_in, ident) if r["status"] == "confirmed"]
    unresolved = [{"input": r["input"], "source": d.get("source_label"), "status": r["status"], "reason": r["reason"],
                   "candidates": [{k: c[k] for k in ("item_seq", "item_name", "entp_name", "cancel_status")} for c in r["candidates"][:5]]}
                  for d, r in zip(meds_in, ident) if r["status"] != "confirmed"]

    seqs = sorted({r["chosen"]["item_seq"] for _, r in conf})
    with ThreadPoolExecutor(max_workers=8) as ex:
        fetched = dict(zip(seqs, ex.map(fetch, seqs)))
    docs = {s: f.get("nb_xml") for s, f in fetched.items()}

    entries = []
    for d, r in conf:
        f = fetched[r["chosen"]["item_seq"]]
        e = copy.deepcopy(f["med"])
        e.update({"input_name": r["input"], "source_label": d.get("source_label") or "불명", "confirmed": True,
                  "dose": {"per_time": _num(d.get("per_time")), "times_per_day": _num(d.get("times_per_day")),
                           "days": _num(d.get("days")), "dispensed_date": d.get("dispensed_date")},
                  "match": {"score": r["chosen"]["score"], "reason": r["reason"], "name_status": r["input_status"]}})
        fam = r.get("family")
        if fam:                                   # 같은 제품의 함량이 여러 개: 제품은 확정, 함량은 미확정
            e["item_name"] = fam["label"]
            e["strength_unconfirmed"] = True
            e["variant_item_seqs"] = [v["item_seq"] for v in fam["variants"]]
            e["variant_strengths"] = [s for s in fam["strengths"] if s]
            sts = ", ".join(e["variant_strengths"]) or "여러 종류"
            warnings.append(f"'{r['input']}'은(는) 같은 제품에 함량이 여러 개({sts})라 하나로 특정하지 못했습니다. 같은 제품으로 보고 점검했으니, 약봉투에서 함량을 확인하세요.")
        if r["input_status"] != "확실" or r["reason"].startswith(("근사", "대체")):
            how = {"잘림": "잘린 이름과 앞부분이 일치", "불확실": "불확실한 글자를 허가정보와 대조"}.get(r["input_status"], "근사 일치")
            warnings.append(f"사진의 '{r['input']}' → '{e.get('item_name')}'로 판단({how}). 약봉투와 이름을 대조해 보세요.")
        warnings += f["warnings"]
        if e.get("cancel_status", "정상") not in ("정상", "미확인"):
            warnings.append(f"{e['item_name']}: 허가 상태 '{e['cancel_status']}' → DUR 정보가 없을 수 있음")
        entries.append(e)
    entries, w = merge_registrations(entries)
    warnings += w
    shown = relevant_topics(person, agent.get("conditions") or [])
    extra, cond_unchecked = other_conditions(agent.get("conditions") or [])
    for e in entries:
        e["course"] = course_of(e, as_of)
        lt = label_topics(docs.get(e["item_seq"]), topics=shown)
        for key, kws in extra.items():
            n = condition_notes(docs.get(e["item_seq"]), kws)
            if n:
                lt[key] = n
        e["label_topics"] = lt
    cond_no_hit = [k for k in extra if not any(k in e["label_topics"] for e in entries)]
    shown = shown + list(extra)

    duplicates = find_duplicates2(entries)
    current = [e for e in entries if e["course"]["status"] in ("복용 중", "기간 불명")]
    n_cur = len({e["item_seq"] for e in current})
    poly = {"count_current_or_unknown": n_cur, "count_all_records": len({e["item_seq"] for e in entries}), "as_of": as_of.isoformat(),
            "level": "과다 다약제(10개 이상)" if n_cur >= 10 else ("다약제(5개 이상)" if n_cur >= 5 else "해당 없음"),
            "note": "복용 중이거나 기간을 알 수 없는 의약품 수 기준. 기준 숫자는 일반적으로 쓰는 값이며 출처를 확인해 사용하세요."}

    supplements, supp_notes = [], []
    with_doc = [e for e in entries if docs.get(e["item_seq"])]          # 허가 문서 본문을 가져온 약만 대조할 수 있다
    for s in supps_in:
        kws = supplement_keywords(s)
        mine = []
        for e in with_doc:
            for h in find_interactions(docs.get(e["item_seq"]), kws)[:2]:
                mine.append({"supplement": s.get("name"), "drug": e["item_name"], "keywords": h["keywords"],
                             "article": h["article"], "text": h["text"],
                             "link": e["doc_links"]["nb"], "note": "허가 문서에 적힌 문구 일치 안내입니다. 문구가 없다고 안전하다는 뜻이 아닙니다."})
        supp_notes += mine
        if not kws:
            res = "이름에서 대조할 성분 키워드를 찾지 못해 허가 문서와 대조하지 못했습니다"
        elif not with_doc:
            res = "대조할 수 있는 확정된 약(허가 문서 본문)이 없어 대조하지 못했습니다"
        elif mine:
            res = f"복용 중인 약 {len(with_doc)}개의 허가 문서와 대조한 결과 일치 문구 {len(mine)}건 (supplement_label_notes 참고)"
        else:
            res = f"복용 중인 약 {len(with_doc)}개의 허가 문서와 대조한 결과 일치 문구가 없었습니다. 문구가 없다고 안전하다는 뜻은 아닙니다"
        supplements.append({"name": s.get("name"), "ingredient": s.get("ingredient"), "strength": s.get("strength"),
                            "source": s.get("source_label"), "category": "영양제", "keywords": kws,
                            "label_check": {"drugs_compared": len(with_doc), "matched": len(mine), "result": res}})

    allergy = match_allergies(entries, agent.get("allergies") or [])
    for n_ in unresolved:
        warnings.append(f"'{n_['input']}'은(는) 식별하지 못해 점검에서 제외했습니다(후보 {len(n_['candidates'])}개).")

    report = {"person": person, "conditions_reported": agent.get("conditions") or [], "allergies_reported": agent.get("allergies") or [],
              "medications": entries, "unresolved": unresolved, "duplicates": duplicates, "polypharmacy": poly,
              "allergy_matches": allergy, "supplements": supplements, "supplement_label_notes": supp_notes,
              "label_topics_shown": shown, "conditions_not_found_in_labels": cond_no_hit, "conditions_unchecked": cond_unchecked, "warnings": warnings, "scope_note": SCOPE_NOTE, "agent_notes": agent.get("notes") or []}
    report["summary_text"] = make_summary(report, today)
    return report


_DROP_MED = ("appearance", "edi_code", "narcotic_kind", "main_ingredients_raw", "rare_drug_yn", "cancel_date", "source_changed_date", "input_name")


def _prune(o):
    """None/빈 문자열/빈 목록/빈 dict 제거 (모델에게 줄 때 크기를 줄인다)"""
    if isinstance(o, dict):
        o = {k: _prune(v) for k, v in o.items()}
        return {k: v for k, v in o.items() if v not in (None, "", [], {})}
    if isinstance(o, list):
        return [_prune(v) for v in o]
    return o


def _cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n - 1] + "…"


def compact_report(rep: dict, per_topic: int = 1, max_len: int = 200) -> dict:
    """에이전트 B(모델)에게 돌려줄 간소화 버전. 전체 버전(rep)은 로그/디버깅용.
    첨가제 목록·성분 M코드·중복 링크는 뺀다(알레르기 대조는 코드가 끝낸 뒤 allergy_matches로 전달)."""
    r = copy.deepcopy(rep)
    r.pop("agent_notes", None)
    for e in r["medications"]:
        for k in _DROP_MED + ("additives", "confirmed"):
            e.pop(k, None)
        e["match"] = e["match"]["reason"]
        e["ingredients"] = [{k: v for k, v in i.items() if k != "m_code"} for i in e.get("ingredients", [])]
        e["label_link"] = (e.pop("doc_links", None) or {}).get("nb")
        if len(e.get("sources") or []) <= 1:
            e.pop("sources", None)
        e["label_topics"] = {t: [{"article": x["article"], "text": _cut(x["text"], max_len)} for x in v[:per_topic]]
                             for t, v in e.get("label_topics", {}).items()}
    for n in r["supplement_label_notes"]:
        n.pop("note", None)
    return _prune(r)


def make_summary(rep: dict, today: datetime.date) -> str:
    p = rep["person"]
    lines = [f"[복용목록요약 v1 | 생성 {today.isoformat()}]",
             f"환자: {p['age'] if p['age'] else '나이불명'}세 {p['sex']}"]
    for e in rep["medications"]:
        d, c = e["dose"], e["course"]
        lines.append(f"- {e['item_name']} | 품목코드 {e['item_seq']} | 조제 {d.get('dispensed_date') or '불명'} | "
                     f"1회 {_fmt(d['per_time'])} 하루 {_fmt(d['times_per_day'])}회 {_fmt(d['days'])}일 | {e['source_label']} | {c['status']}")
    for s in rep["supplements"]:
        lines.append(f"- (영양제) {s['name']} | 성분 {s['ingredient'] or '불명'} | {s['source']}")
    for u in rep["unresolved"]:
        lines.append(f"- (미식별) {u['input']} | {u['source']}")
    return "\n".join(lines)


if __name__ == "__main__":
    from pill_identify import KEY
    if not KEY:
        sys.exit("환경변수 DATA_GO_KR_KEY가 없습니다.")
    agent = json.load(open(sys.argv[1], encoding="utf-8"))
    as_of = _date(sys.argv[2]) if len(sys.argv) > 2 else None
    rep = build_report(agent, as_of=as_of)
    json.dump(rep, open("report_result.json", "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    comp = compact_report(rep)
    json.dump(comp, open("report_compact.json", "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"[크기] 전체 {len(json.dumps(rep, ensure_ascii=False))}자 / 간소화 {len(json.dumps(comp, ensure_ascii=False))}자")
    p = rep["person"]
    print(f"환자: {p['age']}세 {p['sex']} 임신 {p['pregnant']} 수유 {p['breastfeeding']} / 확인필요 {p['needs']}")
    print(f"복용 확정 {len(rep['medications'])}개 / 미식별 {len(rep['unresolved'])}개 / 영양제 {len(rep['supplements'])}개")
    for e in rep["medications"]:
        print(f"  - {e['item_name']} [{e['cancel_status']}] {e['course']['status']} ({e['source_label']})")
    for u in rep["unresolved"]:
        print(f"  ? {u['input']} -> " + " / ".join(c["item_name"] for c in u["candidates"]))
    for d in rep["duplicates"]:
        print(f"  ※ 성분 중복 {d['ingredient']}: {d['status']} (겹침 {d['overlap_days']}일) ← {[i['name'] for i in d['items']]}")
    print("다약제:", rep["polypharmacy"]["level"], rep["polypharmacy"]["count_current_or_unknown"], "개")
    for a in rep["allergy_matches"]:
        print(f"  [알레르기 일치] {a['term']} ← {a['item']} ({a['where']}: {a['matched']})")
    for n in rep["supplement_label_notes"]:
        print(f"  [영양제 문구] {n['supplement']} × {n['drug']} {n['keywords']}: {n['text'][:80]}")
    for w in rep["warnings"]:
        print("  [경고]", w)
    print("\n" + rep["summary_text"])
    print(f"\nAPI 호출 {CALLS['n']}회")
