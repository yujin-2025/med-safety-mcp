"""복약 안전 점검 MCP 서버 (①~③ 통합 도구)

도구
  check_medications(agent_json, as_of="")  에이전트 A의 출력(JSON 문자열)을 받아 식별·허가정보·점검 결과를 돌려준다
  (도구 정의는 릴리스 때 고정되므로 이름·설명·입력 스키마를 바꾸면 새 릴리스가 필요하다)

환경변수
  DATA_GO_KR_KEY  공공데이터포털 Decoding 인증키 (Secret으로 등록)
  MCP_PORT        기본 8000 (Builder에서 8080은 사용 불가, PORT 이름은 예약어라 쓰지 않는다)
"""
import re
import time
from datetime import datetime, timezone

import requests
import copy, json, os, traceback
from functools import lru_cache

from mcp.server.fastmcp import FastMCP

import report as _report
from med_profile import fetch_one
from pill_identify import CALLS, KEY, identify_one
from concurrent.futures import ThreadPoolExecutor

mcp = FastMCP("med-safety", host="0.0.0.0", port=int(os.environ.get("MCP_PORT", "8000")))
DUR_URL = (
    "https://apis.data.go.kr/1471000/DURPrdlstInfoService03/"
    "getUsjntTabooInfoList03"
)

build_report = _report.build_report
compact_report = _report.compact_report


@lru_cache(maxsize=256)
def _fetch_cached(item_seq: str):
    """같은 품목의 허가 상세는 서버가 켜져 있는 동안 다시 부르지 않는다(공공데이터 호출 수·시간 절약)."""
    return fetch_one(item_seq)


_ident_cache = {}


def _identify_cached(drug: dict):
    """식별에 성공한 약은 같은 입력이면 다시 검색하지 않는다. 실패(미식별)는 일시 오류일 수 있어 저장하지 않는다."""
    key = json.dumps(drug, sort_keys=True, ensure_ascii=False)
    if key in _ident_cache:
        return copy.deepcopy(_ident_cache[key])
    res = identify_one(drug)
    if res.get("status") == "confirmed":
        if len(_ident_cache) > 512:
            _ident_cache.clear()
        _ident_cache[key] = copy.deepcopy(res)
    return res


@mcp.tool()
def check_medications(agent_json: str, as_of: str = "") -> dict:
    """복약 안전 점검. 약 이름 식별 → 식약처 허가정보 조회 → 성분 중복·기간 겹침·다약제·알레르기 문자열 일치·허가문서 주의사항 인용을 한 번에 수행한다.

    agent_json: 에이전트 A(추출 에이전트)가 낸 JSON을 문자열 그대로 넣는다.
                키: drugs[], patient_age, patient_birth_year, patient_sex, identity_conflict, notes[],
                    patient_health{pregnant, breastfeeding, conditions[], allergies[]}
                    (patient_health가 없으면 예전 형식의 최상위 pregnant/breastfeeding/conditions/allergies도 읽는다)
    as_of: 'YYYY-MM-DD' 형식의 기준일(생략하면 오늘). 복용 중/종료 판단과 다약제 계산에 쓴다.
    반환: person, conditions_reported, allergies_reported, medications, unresolved, duplicates, polypharmacy,
          allergy_matches, supplements, supplement_label_notes, label_topics_shown,
          conditions_not_found_in_labels, conditions_unchecked, warnings, scope_note, summary_text, api_calls
          (값이 빈 키는 생략된다. 오류가 나면 {"error": ...}만 돌려준다)
    소아 용량·체중 기반 용량·수치 기반 용량 판정은 하지 않는다(scope_note 참고).
    기저 질환은 신장·간 외에도 입력한 병명이 허가문서 금기·주의 문단에 있는지 문자열로 찾아 인용한다. 찾지 못했다고 안전하다는 뜻은 아니다.
    """
    try:
        if not KEY:
            return {"error": "서버에 DATA_GO_KR_KEY가 설정되지 않았습니다."}
        try:
            agent = json.loads(agent_json) if isinstance(agent_json, str) else dict(agent_json)
        except (ValueError, TypeError) as e:
            return {"error": f"agent_json을 JSON으로 읽지 못했습니다: {e}"}
        if not isinstance(agent, dict) or not isinstance(agent.get("drugs"), list):
            return {"error": "agent_json에 drugs 목록이 없습니다."}
        d = None
        if as_of:
            try:
                d = _report._date(as_of)
            except Exception:
                d = None
            if d is None:
                return {"error": "as_of는 YYYY-MM-DD 형식이어야 합니다."}
        n0 = CALLS["n"]
        rep = build_report(agent, as_of=d, fetch=_fetch_cached, identify=_identify_cached)
        out = compact_report(rep)
        out["api_calls"] = CALLS["n"] - n0          # 동시에 여러 요청이 오면 근사값
        return out
    except Exception as e:                        # 도구가 죽지 않고 이유를 돌려주게 한다
        traceback.print_exc()
        return {"error": f"점검 중 오류: {type(e).__name__}: {e}"}



def _dur_rows(item_seq: str, deadline: float, url: str = DUR_URL):
    page = 1
    seen = 0

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("DUR 조회 시간 초과")

        response = requests.get(
            url,
            params={
                "serviceKey": KEY,
                "itemSeq": item_seq,
                "type": "json",
                "pageNo": page,
                "numOfRows": 100,
            },
            timeout=min(10, remaining),
        )
        response.raise_for_status()
        data = response.json()
        payload = data.get("response", data)
        if str(payload["header"]["resultCode"]) not in {"00", "0"}:
            raise ValueError("DUR API가 오류를 반환했습니다.")

        body = payload["body"]
        total = int(body["totalCount"])
        if total == 0 and seen == 0:
            return

        rows = body.get("items")
        if not isinstance(rows, list) or not rows:
            raise ValueError("DUR 응답에 조회할 페이지가 누락됐습니다.")

        for row in rows:
            if str(row["ITEM_SEQ"]).strip() != item_seq:
                raise ValueError("요청한 품목코드와 응답이 다릅니다.")
            yield row

        seen += len(rows)
        if seen >= total:
            return
        page += 1


@mcp.tool()
def dur_check(item_seqs: list[str]) -> dict:
    """확정된 의약품 품목코드 목록으로 식약처 DUR 병용금기 기록을 조회한다.

    item_seqs: check_medications 결과 medications[].item_seq의 9자리 문자열 목록.
    matches는 조건 문구 없는 일치, needs_review는 조건 문구가 있는 일치다.
    unchecked에는 조회를 마치지 못한 품목코드가 들어간다.
    """
    codes = list(dict.fromkeys(code.strip() for code in item_seqs))
    if any(not re.fullmatch(r"[0-9]{9}", code) for code in codes):
        return {"status": "invalid_input", "error": "9자리 품목코드만 넣어 주세요."}
    if len(codes) < 2:
        return {"status": "insufficient_items", "matches": [], "needs_review": []}
    if not KEY:
        return {"status": "lookup_failed", "error": "DATA_GO_KR_KEY가 없습니다."}

    code_set = set(codes)
    findings = {}
    unchecked = []
    # deadline = time.monotonic() + 22
    started_at = time.monotonic()
    deadline = started_at + 60

    def lookup_item(code: str):
        item_findings = {}
        error = None

        try:
            for row in _dur_rows(code, deadline):
                partner = str(row["MIXTURE_ITEM_SEQ"]).strip()
                if partner == code or partner not in code_set:
                    continue

                pair = tuple(sorted((code, partner)))
                reason = str(row.get("PROHBT_CONTENT") or "").strip()
                date = str(row.get("NOTIFICATION_DATE") or "").strip()
                condition = str(row.get("REMARK") or "").strip()
                item_findings[(pair, reason, date, condition)] = {
                    "item_seqs": list(pair),
                    "reason": reason,
                    "notification_date": date,
                    "condition": condition,
                }

        except (requests.RequestException, TimeoutError, KeyError, TypeError, ValueError) as exc:
            response = getattr(exc, "response", None)
            error = (
                type(exc).__name__,
                time.monotonic() - started_at,
                getattr(response, "status_code", None),
            )

        return code, item_findings, error

    with ThreadPoolExecutor(max_workers=3) as executor:
        for code, item_findings, error in executor.map(lookup_item, codes):
            findings.update(item_findings)
            if error is not None:
                unchecked.append(code)
                error_type, elapsed, http_status = error
                print(
                    f"[dur_check] item_seq={code} error={error_type} "
                    f"elapsed={elapsed:.2f}s http_status={http_status}",
                    flush=True,
                )

    return {
        "status": "incomplete" if unchecked else "complete",
        "matches": [item for item in findings.values() if not item["condition"]],
        "needs_review": [item for item in findings.values() if item["condition"]],
        "unchecked": unchecked,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


PATIENT_DUR_ENDPOINTS = {
    "elderly_caution": "getOdsnAtentInfoList03",
    "age_contraindication": "getSpcifyAgrdeTabooInfoList03",
    "pregnancy_contraindication": "getPwnmTabooInfoList03",
}


def _age_applies(reason: str, age: int | None) -> bool | None:
    if age is None:
        return None

    rule = re.fullmatch(
        r"(?:만\s*)?(\d{1,3})\s*세\s*(미만|이하|이상|초과)",
        reason,
    )
    if not rule:
        return None

    cutoff, operator = int(rule[1]), rule[2]
    return {
        "미만": age < cutoff,
        "이하": age <= cutoff,
        "이상": age >= cutoff,
        "초과": age > cutoff,
    }[operator]


@mcp.tool()
def dur_patient_check(
    item_seqs: list[str],
    patient_age: int | None = None,
    pregnant: bool | None = None,
) -> dict:
    """확정 품목의 노인주의·특정연령대금기·임부금기를 조회한다.

    item_seqs는 check_medications가 반환한 확정 품목코드 목록이다.
    환자의 만 나이와 임신 여부는 확인된 값만 넣는다.
    나이 0은 기존 입력 규칙에 따라 불명으로 처리한다.
    needs_review는 적용 조건 확인이 필요한 기록이다.
    unchecked는 조회를 마치지 못한 항목이다.
    """
    codes = list(dict.fromkeys(code.strip() for code in item_seqs))
    if not codes or any(not re.fullmatch(r"[0-9]{9}", code) for code in codes):
        return {"status": "invalid_input", "error": "확정된 9자리 품목코드가 필요합니다."}
    if patient_age is not None and not 0 <= patient_age <= 130:
        return {"status": "invalid_input", "error": "확인된 만 나이를 입력해 주세요."}
    if not KEY:
        return {"status": "lookup_failed", "error": "DATA_GO_KR_KEY가 없습니다."}

    age = patient_age or None
    applicable = {
        "elderly_caution": None if age is None else age >= 65,
        "age_contraindication": None,
        "pregnancy_contraindication": pregnant,
    }
    skipped = [category for category, applies in applicable.items() if applies is False]
    matches, needs_review, unchecked = [], [], []
    deadline = time.monotonic() + 22
    base_url = DUR_URL.rsplit("/", 1)[0]

    for code in codes:
        for category, operation in PATIENT_DUR_ENDPOINTS.items():
            if category in skipped:
                continue

            identity = {"item_seq": code, "category": category}
            try:
                for row in _dur_rows(code, deadline, f"{base_url}/{operation}"):
                    reason = str(row.get("PROHBT_CONTENT") or "").strip()
                    condition = str(row.get("REMARK") or "").strip()
                    applies = applicable[category]
                    if category == "age_contraindication":
                        applies = _age_applies(reason, age)
                    if applies is False and not condition:
                        continue

                    finding = {
                        **identity,
                        "reason": reason,
                        "condition": condition,
                        "notification_date": str(
                            row.get("NOTIFICATION_DATE") or ""
                        ).strip(),
                    }
                    if applies is True and not condition and (reason or category == "elderly_caution"):
                        target = matches
                    else:
                        target = needs_review
                    if finding not in target:
                        target.append(finding)
            except (requests.RequestException, TimeoutError, KeyError, TypeError, ValueError):
                unchecked.append(identity)

    return {
        "status": "incomplete" if unchecked else "complete",
        "matches": matches,
        "needs_review": needs_review,
        "unchecked": unchecked,
        "skipped": skipped,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }

if __name__ == "__main__":
    mcp.run(transport="streamable-http")
