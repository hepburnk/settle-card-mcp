#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""병원비 정산 카드 — 규칙 엔진 (프로토타입)

설계 원칙
1) 돈이 걸린 계산은 LLM이 아니라 규칙표에서만 나온다. 같은 입력이면 같은 카드가 나온다.
2) 모르는 것은 0원이라고 말하지 않는다. '모름'은 범위와 확인 창구로 돌려준다.
3) 모든 판정에는 근거(연도·법령·출처)를 붙인다.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

RULEBOOK_PATH = Path(__file__).with_name("rulebook.json")
WON = 10000  # 만 원 단위 표기용


def load_rulebook(path: Path = RULEBOOK_PATH) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _won(amount: int) -> str:
    """12,345,678 -> '1,235만 원' (만 원 미만은 버림)"""
    man = amount // WON
    return f"{man:,}만 원"


def _manwon(amount: int) -> str:
    if amount == 0:
        return "0원"
    if amount < WON:
        return f"{amount:,}원"
    return _won(amount)


# ---------------------------------------------------------------- 분위 추정
def estimate_tier(monthly_premium: Optional[int], subscriber: Optional[str],
                  rb: Dict[str, Any], year: int = 2025) -> Dict[str, Any]:
    """월 건강보험료로 소득분위 구간을 추정한다. 확정이 아니라 추정임을 함께 돌려준다."""
    if not monthly_premium or subscriber not in ("직장", "지역", "피부양자"):
        return {"tier": None, "basis": "보험료 미입력"}
    kind = "직장" if subscriber == "피부양자" else subscriber
    cuts: List[int] = rb["tier_premium_band"][kind]
    bands: List[str] = rb["tier_premium_band"]["bands"]
    basis_year = int(rb["tier_premium_band"].get("basis_year") or 2025)
    if year == basis_year:
        basis = f"{subscriber} 월 보험료 {monthly_premium:,}원 ({basis_year}년 진료분 기준보험료 구간)"
    else:
        basis = (f"{subscriber} 월 보험료 {monthly_premium:,}원 "
                 f"({year}년 진료분 분위는 아직 확정 전이라 {basis_year}년 기준보험료 구간으로 추정)")
    for idx, cut in enumerate(cuts):
        if monthly_premium <= cut:
            return {"tier": bands[idx], "basis": basis, "provisional": True}
    return {"tier": "10", "basis": basis, "provisional": True}


def cap_for(year: int, tier: str, nursing_over_120: bool, rb: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    table = rb["cap_table"].get(str(year))
    if not table:
        return None
    row = table["tiers"][tier]
    value = row["nursing_over_120"] if nursing_over_120 else row["general"]
    return {"cap": value, "tier": tier, "year": year,
            "nursing": nursing_over_120, "source": table["source"]}


def highest_cap(year: int, rb: Dict[str, Any]) -> int:
    return rb["cap_table"][str(year)]["tiers"]["10"]["general"]


# ---------------------------------------------------------------- 정산 시점
def cap_notice_date(year: int, rb: Dict[str, Any]) -> date:
    """진료연도 year의 본인부담상한제 지급신청 안내문 발송 시작일(진료 다음 해 8월 말).

    2025년 진료분은 2026-08-31부터 안내문이 나갔다(보건복지부·공단 2026-08-30 보도자료).
    2026년 진료분은 2027년 8월경이다. 지급동의계좌를 등록해 둔 사람은 안내 뒤 자동 지급된다.
    """
    spec = (rb.get("cap_settlement") or {}).get("notice_from") or {"month": 8, "day": 31}
    return date(year + 1, int(spec.get("month", 8)), int(spec.get("day", 31)))


# ---------------------------------------------------------------- 재난적의료비
def _hh_key(n: int) -> str:
    if n <= 1:
        return "1"
    if n >= 5:
        return "5+"
    return str(n)


def disaster_band(household_size: int, subscriber: Optional[str], monthly_premium: Optional[int],
                  rb: Dict[str, Any]) -> Dict[str, Any]:
    """가구원 수·가입 구분·월 보험료로 재난적의료비 기준금액 구간을 찾는다(고시 별표 1·2).

    state = known(구간 확정) / over(소득 기준 초과 → 개별심사) / unknown(보험료 미입력 → 범위)
    """
    dm = rb["disaster_medical"]["premium_bands"]
    size = "1" if household_size <= 1 else "2+"
    amounts: List[int] = dm["amounts"][size]
    hh = _hh_key(household_size)
    kind = "지역" if subscriber == "지역" else "직장"  # 피부양자는 직장가입자 가구로 본다
    if not monthly_premium or subscriber not in ("직장", "지역", "피부양자"):
        return {"state": "unknown", "low": amounts[0], "high": amounts[-1], "size": size}
    caps: List[int] = dm["caps"][hh][kind]
    if monthly_premium > caps[-1]:
        review: List[int] = dm["individual_review"]["amounts"][size]
        return {"state": "over", "size": size, "kind": kind, "hh": hh, "cap": caps[-1],
                "review_range": [review[0], review[-1]], "review_steps": review}
    for i, cut in enumerate(caps):
        if monthly_premium <= cut:
            label = f"{household_size}인 가구·{kind} 월 {cut:,}원 이하 구간"
            return {"state": "known", "size": size, "threshold": amounts[i],
                    "rate": dm["rates"][i], "cap": cut, "band_index": i + 1, "label": label,
                    "kind": kind, "hh": hh}
    return {"state": "unknown", "low": amounts[0], "high": amounts[-1], "size": size}


# ---------------------------------------------------------------- 날짜 계산
def _d(value: Optional[str]) -> Optional[date]:
    return date.fromisoformat(value) if value else None


def due_after(base: Optional[str], days: int) -> Optional[str]:
    d = _d(base)
    return (d + timedelta(days=days)).isoformat() if d else None


# ---------------------------------------------------------------- 메인 분석
def analyze(case: Dict[str, Any], rb: Optional[Dict[str, Any]] = None,
            allow_missing_date: bool = False, today: Optional[date] = None) -> Dict[str, Any]:
    """사례를 카드로 만든다.

    allow_missing_date=True 이면 퇴원일이 없어도 금액 판정 카드를 만든다(기한은 날짜 대신 규칙으로).
    금액(급여 본인부담금)이 없을 때는 이 값과 무관하게 질문 카드만 돌려준다.
    today를 넣으면 '상한제 안내문이 아직 나오지 않은 진료연도'인지 계산에 쓴다(기본값 오늘).
    """
    rb = rb or load_rulebook()
    today = today or date.today()
    year = int(case.get("year") or 2025)
    coverage = case.get("coverage") or "건강보험"
    patient = case.get("patient") or {}
    visits: List[Dict[str, Any]] = case.get("visits") or []
    nursing = bool(case.get("nursing_over_120_days"))

    card: Dict[str, Any] = {
        "title": "병원비 정산 카드",
        "year": year,
        "patient": patient,
        "coverage": coverage,
        "questions": [],
        "items": [],
        "documents": [],
        "deadlines": [],
        "actions": [],
        "caveats": [],
        "sources": [],
        "verdict": "",
        "pending": [],
        "consistent_key": None,
    }

    # 1) 필수 입력 점검 — 최대 3개만 묻는다
    q: List[str] = []
    if not case.get("annual_covered_self") and not visits:
        q.append("올해 병원에 낸 '급여 본인부담금' 합계(영수증의 급여 항목)를 알려주세요.")
    if not case.get("last_visit_date") and not visits and not allow_missing_date:
        q.append("퇴원일(마지막 진료일)을 알려주세요. 기한 계산에 필요합니다.")
    card["questions"] = q[:3]
    if q:
        card["verdict"] = "확인 필요 — 최소 입력 3개가 남았습니다."
        card["consistent_key"] = _case_key(case)
        return card

    # 2) 연간 급여 본인부담금
    if case.get("annual_covered_self"):
        covered_self = int(case["annual_covered_self"])
    else:
        covered_self = sum(int(v.get("covered_self") or 0) for v in visits)
    noncovered = sum(int(v.get("noncovered") or 0) for v in visits) + int(case.get("noncovered") or 0)
    patient_burden = covered_self + noncovered

    last_visit = case.get("last_visit_date") or (visits[-1].get("date") if visits else None)
    if allow_missing_date and not last_visit:
        card["pending"].append("퇴원일(최종 진료일) — 알려주시면 기한을 날짜로 계산합니다.")
    diagnosis = case.get("diagnosis")
    diag_date = case.get("diagnosis_date")

    # 3) 보험 종류별 분기 — 상한제는 건강보험 급여에만 적용된다
    if coverage != "건강보험":
        card["verdict"] = (f"{coverage} 진료는 본인부담상한제 대상이 아닙니다. "
                           "보상·급여 창구와 서류를 카드에 정리했습니다.")
        card["items"].append({
            "name": f"{coverage} 보상 청구",
            "status": "해당",
            "amount": None,
            "reason": "자동차보험·산업재해는 건강보험 급여가 아니라 각 보험의 보상 기준을 따릅니다.",
            "action": "접수번호와 사고·재해 확인서를 준비해 보험사(또는 근로복지공단)에 청구하세요.",
            "channel": ["보험사 고객센터", "근로복지공단(산재)"] if coverage == "산업재해" else ["가입 보험사"],
        })
        card["documents"].extend(_tag(rb["documents"]["실손보험"], f"{coverage} 보상 청구"))
        card["caveats"].append("건강보험 본인부담상한제·재난적의료비는 이 진료에 적용되지 않습니다.")
        card["sources"].append({"name": "국민건강보험공단 본인부담액상한제 안내", "url": "https://www.nhis.or.kr/static/html/wbma/wbmac0209.html"})
        card["consistent_key"] = _case_key(case)
        return card

    # 3.5) 상한제 정산 시점 — 개인별 상한액은 진료 다음 해 8월경 확정되고 그때 안내문이 나간다
    notice = case.get("notice_received_date")
    notice_open = cap_notice_date(year, rb)
    settled = bool(notice) or today >= notice_open
    when = f"{notice_open.year}년 {notice_open.month}월경"

    # 4) 분위·상한액
    tier_info = {"tier": case.get("tier"), "basis": "이용자 입력"}
    if not tier_info["tier"]:
        tier_info = estimate_tier(case.get("monthly_premium"), case.get("subscriber"), rb, year)
    tier = tier_info["tier"]
    card["tier"] = tier_info

    refund_min: Optional[int] = None
    refund_max: Optional[int] = None
    cap_info: Optional[Dict[str, Any]] = None

    if tier:
        cap_info = cap_for(year, tier, nursing, rb)
        if cap_info:
            refund = max(0, covered_self - cap_info["cap"])
            refund_min = refund_max = refund
            card["items"].append({
                "name": "본인부담상한제 초과금",
                "status": ("신청 대상" if settled else f"확정 전({when} 안내 예정)") if refund > 0 else "이번 진료만으로는 0원",
                "amount": refund,
                "reason": (f"{year}년 {tier}분위 상한액 {_manwon(cap_info['cap'])}"
                           + ("(요양병원 120일 초과 기준)" if nursing else "")
                           + f", 연간 급여 본인부담금 {_manwon(covered_self)}"),
                "action": (
                    ("공단 앱에서 미지급금을 조회하고 신청하세요. 지급동의계좌를 함께 등록하면 다음부터 자동 지급됩니다."
                     if settled else
                     f"지금은 조회해도 지급 대상으로 뜨지 않습니다. 지급동의계좌를 미리 등록해 두면 {when} 안내문을 받은 뒤 신청 없이 자동 지급됩니다(1577-1000).")
                    if refund > 0 else
                    "이 건만으로는 상한액을 넘지 않았습니다. 올해 다른 병원·약국 진료를 합산해 조회해 보세요."),
                "channel": rb["channels"]["상한제"],
                "source": cap_info["source"],
            })
    else:
        cap_low = cap_for(year, "1", nursing, rb)["cap"]        # 가장 낮은 상한액
        cap_high = cap_for(year, "10", nursing, rb)["cap"]      # 가장 높은 상한액
        refund_min = max(0, covered_self - cap_high)
        refund_max = max(0, covered_self - cap_low)
        card["items"].append({
            "name": "본인부담상한제 초과금",
            "status": "분위 확인 필요",
            "amount": None,
            "amount_range": [refund_min, refund_max],
            "reason": (f"연간 급여 본인부담금 {_manwon(covered_self)}. "
                       f"{year}년 상한액이 {_manwon(cap_low)}~{_manwon(cap_high)}이라 "
                       f"환급액은 {_manwon(refund_min)}~{_manwon(refund_max)} 사이로 추정됩니다."),
            "action": ("공단 앱·누리집에서 본인 분위와 확정 금액을 1분 안에 조회할 수 있습니다." if settled else
                       f"{when} 개인별 상한액이 확정된 뒤 공단 앱에서 조회할 수 있습니다. 그때까지 지급동의계좌를 등록해 두세요."),
            "channel": rb["channels"]["상한제"],
            "source": rb["cap_table"][str(year)]["source"],
        })

    # 5) 사전급여 이상 신호 — 한 기관에서 최고상한액을 넘겨 냈다면 확인이 먼저다
    top = highest_cap(year, rb)
    per_facility = [int(v.get("covered_self") or 0) for v in visits if v.get("covered_self")]
    if per_facility and max(per_facility) > top:
        alt_prepaid = max(0, max(per_facility) - top)  # 사전급여로 이미 병원이 청구했어야 하는 초과분
        card["verdict"] = "확인 필요 — 한 병원에서 최고상한액을 넘겨 납부했습니다."
        card["items"].insert(0, {
            "name": "사전급여(병원 직접 청구) 확인",
            "status": "확인 필요",
            "amount": None,
            "reason": (f"한 요양기관에서 {_manwon(max(per_facility))}을 납부했습니다. "
                       f"{year}년 최고상한액 {_manwon(top)}을 넘으면 병원이 초과분 {_manwon(alt_prepaid)}을 "
                       "공단에 직접 청구(사전급여)했어야 합니다. 이미 정산된 금액이면 사후환급 대상이 아닙니다."),
            "action": (f"① 영수증에서 실제 납부액이 {_manwon(top)} 이하인지 확인 "
                       "② 공단 1577-1000에 사전급여 적용 여부 문의. "
                       f"사전급여가 적용되지 않았다면 사후환급은 약 {_manwon(refund_max or 0)}입니다."),
            "channel": rb["channels"]["상한제"],
        })
        card["caveats"].append(f"사전급여가 적용됐다면 실제 납부액은 {_manwon(top)} 이하여야 합니다. 납부액이 더 크다면 예외 상황이므로 공단 확인이 필요합니다.")
        for item in card["items"]:
            if item["name"] == "본인부담상한제 초과금":
                item["status"] = "사전급여 확인 후 신청"
                item["severe_note"] = "사전급여가 적용된 건이면 이 금액은 대상이 아닙니다."
    elif refund_max and refund_max > 0:
        if settled:
            start = "지금 신청하면 "
        else:
            start = f"{when} 안내문을 받은 뒤 신청하면 "
        if refund_min == refund_max:
            lead = f"{start}약 {_manwon(refund_min)}을 돌려받을 수 있습니다(추정)."
        elif refund_min == 0:
            lead = (f"{start}최대 {_manwon(refund_max)}까지 돌려받을 수 있습니다"
                    "(분위에 따라 0원일 수도 있습니다, 추정).")
        else:
            lead = f"{start}약 {_manwon(refund_min)}~{_manwon(refund_max)}을 돌려받을 수 있습니다(추정)."
        if not settled:
            lead += (f" {year}년 진료분의 개인별 상한액은 아직 확정 전이라 지금 조회해도 지급 대상으로 뜨지 않습니다. "
                     "지금은 지급동의계좌를 등록해 두세요.")
        card["verdict"] = lead + " 최종 금액은 공단이 확정합니다."
    else:
        card["verdict"] = "이번 진료만으로는 환급액이 0원입니다. 올해 누적 진료비를 합산해 확인해 보세요."

    # 6) 본인부담금환급금 — 계산 대상이 아니라 조회 안내
    card["items"].append({
        "name": "본인부담금환급금(심사 후 과다 납부분)",
        "status": "함께 조회",
        "amount": None,
        "reason": "심평원 심사 결과 기준보다 많이 낸 진료비가 있으면 공단이 별도로 돌려줍니다.",
        "action": ("상한제와 같은 화면에서 함께 조회됩니다." if settled else
                   f"상한제와 같은 화면에서 조회하되, 올해 진료분은 {when} 이후에 뜹니다."),
        "channel": rb["channels"]["본인부담금환급금"],
    })

    # 7) 재난적의료비 — 기준금액은 소득 구간(가구 보험료)에 따라 달라진다(고시 별표 1)
    dm = rb["disaster_medical"]
    assist = case.get("assistance_type")
    household = max(1, int(case.get("household_size") or 1))
    if assist in ("기초생활수급자", "차상위"):
        dm_state: Dict[str, Any] = {
            "state": "known",
            "threshold": int(dm["assist_threshold"]["기초생활수급자·차상위"]),
            "rate": 0.8,
            "label": "기초생활수급자·차상위(보험료 기준 미적용)",
        }
    else:
        dm_state = disaster_band(household, case.get("subscriber"), case.get("monthly_premium"), rb)

    burden_detail = f"급여 {_manwon(covered_self)}" + (f" + 비급여 {_manwon(noncovered)}" if noncovered else "")
    burden_txt = f"본인부담의료비(추정 — {burden_detail}) {_manwon(patient_burden)}"
    dm_status = "기준 미달(추정)"
    dm_reason = ""
    dm_action = ""
    if dm_state["state"] == "known":
        thr = dm_state["threshold"]
        rate = dm_state["rate"]
        if patient_burden > thr:
            dm_status = "신청 가능성 있음"
            dm_reason = (f"{burden_txt}이 기준금액 {_manwon(thr)}({dm_state['label']})을 넘습니다. "
                         f"소득 기준(기준중위소득 100% 이하)은 입력하신 보험료가 이 구간 안에 있고, "
                         f"재산 7억 원 이하 요건을 함께 충족해야 합니다. 지원 비율 {int(rate * 100)}%.")
            dm_action = "공단 지사에 신청하세요. 진단서·영수증·세부내역서가 필요합니다."
        else:
            dm_reason = (f"{burden_txt}이 기준금액 {_manwon(thr)}({dm_state['label']}) 이하입니다. "
                         "진료비가 더 쌓이면 달라질 수 있습니다.")
            dm_action = "연말에 한 번 더 확인하세요. 기준금액은 최종 진료일까지의 의료비 총액으로 따집니다."
    elif dm_state["state"] == "over":
        lo, hi = dm_state["review_range"]
        if patient_burden > lo:
            dm_status = "개별심사 검토"
            dm_reason = (f"{burden_txt}이 기본 소득 기준(보험료 상한)을 넘는 구간입니다. 개별심사 기준금액은 "
                         f"이 가구에서 {_manwon(lo)}~{_manwon(hi)}이고 그 금액을 넘으므로, 재난적의료비지원위원회 심사로 "
                         "지원 여부를 정합니다(지원 비율 50%).")
            dm_action = "공단 지사에 상담해 개별심사 신청을 문의하세요. 위원회 의결이 필요합니다."
        else:
            dm_reason = (f"{burden_txt}이 개별심사 최소 기준금액 {_manwon(lo)}보다 적고, "
                         "보험료도 기본 소득 기준(기준중위소득 100% 이하)을 넘는 구간입니다.")
            dm_action = "다른 진료를 합산하면 달라질 수 있으니 연말에 한 번 더 확인하세요."
    else:
        low, high = dm_state["low"], dm_state["high"]
        band_txt = "1인 가구 120만~330만 원" if household <= 1 else "2인 이상 가구 160만~500만 원"
        if patient_burden > high:
            dm_status = "기준 초과(소득 확인 필요)"
            dm_reason = (f"{burden_txt}이 가장 높은 기준금액 {_manwon(high)}보다 많습니다. 어느 소득 구간이어도 기준을 넘으므로, "
                         "건강보험료로 소득 기준(기준중위소득 100% 이하)과 재산 7억 원 이하만 확인하면 됩니다.")
            dm_action = "공단 1577-1000에 가구 월 건강보험료를 알려주고 소득 구간을 확인한 뒤 지사에 신청하세요."
        elif patient_burden <= low:
            dm_reason = f"{burden_txt}이 가장 낮은 기준금액 {_manwon(low)} 이하입니다."
            dm_action = "다른 진료를 합산하면 달라질 수 있으니 연말에 한 번 더 확인하세요."
        else:
            dm_status = "소득 구간 확인 필요"
            dm_reason = (f"{burden_txt}. 기준금액은 소득 구간에 따라 {band_txt}으로 달라집니다"
                         "(월 보험료가 낮을수록 기준금액도 낮습니다). 보험료를 모르면 기준금액을 하나로 단정할 수 없습니다.")
            dm_action = "가구 월 건강보험료를 알려주시면 기준금액을 확정해 드립니다. 지금은 1577-1000 또는 가까운 지사에서 확인하세요."

    card["items"].append({
        "name": "재난적의료비",
        "status": dm_status,
        "amount": None,
        "reason": dm_reason,
        "action": dm_action,
        "channel": rb["channels"]["재난적의료비"],
        "deadline_days": 180,
        "source": dm["source"],
    })
    if dm_status in ("신청 가능성 있음", "개별심사 검토", "기준 초과(소득 확인 필요)"):
        card["documents"].extend(_tag(rb["documents"]["재난적의료비"], "재난적의료비(소득·재산 기준 충족 시)"))
    if dm_status != "기준 미달(추정)":
        due = due_after(last_visit, 180)
        if due or allow_missing_date:
            card["deadlines"].append({
                "item": "재난적의료비",
                "rule": rb["deadlines"]["재난적의료비"]["rule"],
                "due": due,
                "law": rb["deadlines"]["재난적의료비"]["law"],
            })

    # 8) 산정특례 — 진단명 기반 후보 판정 + 30일 룰
    sc = rb["special_case_diagnoses"]
    candidate_group = None
    if diagnosis:
        for group, names in sc.items():
            if group == "note":
                continue
            if any(n in diagnosis for n in names):
                candidate_group = group
                break
    if candidate_group:
        card["items"].append({
            "name": "산정특례 등록",
            "status": "대상 후보",
            "amount": None,
            "reason": f"진단명 '{diagnosis}'은(는) {candidate_group} 산정특례 대상 질환군에 있습니다. 확진일과 등록 기준 충족 여부는 담당의사가 판단합니다.",
            "action": "원무과에 '산정특례 등록신청서' 작성을 요청하세요. 작성·제출 비용은 청구할 수 없습니다.",
            "channel": rb["channels"]["산정특례"],
            "source": "본인일부부담금 산정특례에 관한 기준(고시 제2026-162호)",
        })
        card["documents"].extend(_tag(rb["documents"]["산정특례"], "산정특례 등록"))
        due = due_after(diag_date, 30)
        if due:
            card["deadlines"].append({
                "item": "산정특례(확진일 소급)",
                "rule": rb["deadlines"]["산정특례"]["rule"],
                "due": due,
                "law": rb["deadlines"]["산정특례"]["law"],
            })
    else:
        if diagnosis:
            card["items"].append({
                "name": "산정특례 등록",
                "status": "해당 없음(진단명 기준)",
                "amount": None,
                "reason": "진단명이 산정특례 대상 질환군에 없습니다. 암·희귀질환·중증난치질환으로 진단받았다면 다시 확인하세요.",
                "action": "해당되면 확진일부터 30일 안에 신청해야 확진일부터 소급됩니다.",
                "channel": rb["channels"]["산정특례"],
            })
        else:
            card["items"].append({
                "name": "산정특례 등록",
                "status": "확인 필요(진단명 미입력)",
                "amount": None,
                "reason": "진단명을 알려주지 않아 대상 여부를 판정하지 않았습니다. 암·희귀질환·중증난치질환이면 확진일부터 30일 안에 등록해야 확진일부터 소급됩니다.",
                "action": "진단명을 알려주시면 대상 여부를 확인해 드립니다.",
                "channel": rb["channels"]["산정특례"],
            })

    # 9) 실손보험 — 가입 여부를 모르므로 '확인' 항목으로
    card["items"].append({
        "name": "실손의료보험",
        "status": "가입 시 청구",
        "amount": None,
        "reason": "비급여를 포함해 실제로 낸 의료비를 보상합니다. 상한제와 중복 보상되지 않는 항목이 있으니 순서를 확인하세요.",
        "action": "보험사 앱에서 청구하세요. 진단서·영수증·세부내역서가 필요합니다.",
        "channel": rb["channels"]["실손보험"],
    })
    card["documents"].extend(_tag(rb["documents"]["실손보험"], "실손보험(가입 시)"))

    # 10) 상한제 서류·기한·오늘 할 일
    card["documents"].extend(_tag(rb["documents"]["상한제"], "본인부담상한제"))
    if case.get("proxy"):
        card["documents"].extend(_tag(rb["documents"]["상한제_대리"], "상한제 대리 신청"))
    notice = case.get("notice_received_date")
    if notice:
        card["deadlines"].append({
            "item": "본인부담상한제 초과금",
            "rule": rb["deadlines"]["상한제"]["rule"],
            "due": due_after(notice, 365 * 3),
            "law": rb["deadlines"]["상한제"]["law"],
        })
    elif settled:
        card["deadlines"].append({
            "item": "본인부담상한제 초과금",
            "rule": "지급신청 안내문을 받은 날부터 3년 (안내문 수령일을 입력하면 날짜로 계산합니다)",
            "due": None,
            "law": rb["deadlines"]["상한제"]["law"],
        })
    else:
        card["deadlines"].append({
            "item": "본인부담상한제 초과금",
            "rule": f"{when} 지급신청 안내문 발송 예정. 안내문을 받은 날부터 3년 (수령일을 입력하면 날짜로 계산합니다)",
            "due": None,
            "law": rb["deadlines"]["상한제"]["law"],
        })

    if settled:
        card["actions"] = [
            "공단 누리집·'건강보험25시' 앱에서 '본인부담상한액 초과금'과 '본인부담금환급금'을 함께 조회",
            "지급동의계좌를 등록해 다음부터 자동으로 받도록 설정(1577-1000 또는 신청서)",
            "다음 진료 전 원무과에 진단서 1부와 세부내역서 발급을 요청",
        ]
    else:
        card["actions"] = [
            f"지급동의계좌 미리 등록 — 공단 1577-1000 또는 누리집 신청서. 등록해 두면 {when} 안내문 뒤 바로 입금됩니다",
            "연말까지 올해 병원·약국 진료비의 급여 본인부담금 영수증을 모아 합산 확인",
            "다음 진료 전 원무과에 진단서 1부와 세부내역서 발급을 요청",
        ]
    if candidate_group:
        card["actions"].append("원무과에 산정특례 등록신청서 작성을 요청(확진일로부터 30일 이내)")

    # 11) 고지
    if any(i["name"] == "재난적의료비" and i["status"] != "기준 미달(추정)" for i in card["items"]):
        card["caveats"].append("실손보험금과 다른 지원금은 재난적의료비 지원액에서 차감됩니다. 두 제도에 모두 해당되면 신청 순서를 공단 지사(1577-1000)에 먼저 상담하세요.")
    if refund_max and refund_max > 0:
        card["caveats"].append("2026년 10월 8일부터는 건강보험료 체납액이 있으면 체납액을 먼저 덜고 지급합니다(국민건강보험법 제44조 제3항).")

    card["caveats"].extend([
        "비급여·선별급여·전액본인부담·2~3인실 상급병실료·추나·임플란트 등은 상한제 합산에서 빠집니다. 영수증 총액과 환급액이 다른 이유입니다.",
        "개인별 상한액과 최종 지급액은 공단이 확정합니다. 이 카드는 추정과 할 일을 정리한 것이지 지급 결정이 아닙니다.",
        "의료적 판단(진단·치료)은 하지 않습니다.",
    ])
    card["sources"].extend([
        {"name": "보건복지부·공단 2025년 진료분 본인부담상한제 지급 개시(2026-08-30)", "url": "https://www.asiae.co.kr/article/2026082923145336542"},
        {"name": "국민건강보험공단 재난적의료비 지원사업 리플릿", "url": "https://www.nhis.or.kr/renewal_popup/poster/20260701_poster_longdesc_1.html"},
        {"name": "국민건강보험공단 중증질환 산정특례 리플릿", "url": "https://www.nhis.or.kr/renewal_popup/poster/20260608_poster_longdesc_1.html"},
    ])
    card["consistent_key"] = _case_key(case)
    return card


def _tag(docs: List[Dict[str, str]], purpose: str) -> List[Dict[str, str]]:
    return [dict(d, **{"for": purpose}) for d in docs]


def _case_key(case: Dict[str, Any]) -> str:
    return json.dumps(case, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------- 카드 렌더링
def _won_range(lo: int, hi: int) -> str:
    return _manwon(lo) if lo == hi else f"{_manwon(lo)}~{_manwon(hi)}"


def render(card: Dict[str, Any]) -> str:
    p = card.get("patient") or {}
    head = [f"【{card['title']}】 {card['year']}년 진료분"
            + (f" · {p.get('age')}세 {p.get('relation') or ''}".rstrip() if p else "")]
    lines: List[str] = list(head)

    if card["questions"]:
        lines.append("")
        lines.append("먼저 세 가지만 알려주세요.")
        for i, q in enumerate(card["questions"], 1):
            lines.append(f"{i}. {q}")
        return "\n".join(lines)

    lines.append("")
    lines.append(f"한 줄 결론 — {card['verdict']}")
    if card.get("tier") and card["tier"].get("tier"):
        lines.append(f"(분위 추정: {card['tier']['tier']} · 근거: {card['tier']['basis']})")
    else:
        lines.append("(분위를 몰라 범위로 계산했습니다. 월 건강보험료를 알려주시면 확정액으로 좁혀 드립니다.)")

    for p in card.get("pending") or []:
        lines.append(f"(아직 모르는 값: {p})")

    lines.append("")
    lines.append("■ 받을 돈")
    for i, item in enumerate(card["items"], 1):
        amount = ""
        if item.get("amount") is not None:
            amount = f" — {_manwon(item['amount'])}"
        elif item.get("amount_range"):
            amount = f" — {_won_range(*item['amount_range'])} (추정 범위)"
        lines.append(f"{i}) {item['name']}{amount} [{item['status']}]")
        lines.append(f"   · {item['reason']}")
        lines.append(f"   · 할 일: {item['action']}")

    if card["documents"]:
        lines.append("")
        lines.append("■ 낼 서류")
        groups: Dict[str, List[Dict[str, str]]] = {}
        for doc in card["documents"]:
            groups.setdefault(doc.get("for", "공통"), []).append(doc)
        for purpose, docs in groups.items():
            lines.append(f"   [{purpose}]")
            seen = set()
            for doc in docs:
                if doc["doc"] in seen:
                    continue
                seen.add(doc["doc"])
                lines.append(f"     - {doc['doc']} ({doc['issuer']})")

    if card["deadlines"]:
        lines.append("")
        lines.append("■ 지킬 기한")
        for dl in card["deadlines"]:
            due = dl["due"] or "날짜 확인 필요"
            lines.append(f"   - {dl['item']}: {due} ({dl['rule']})")

    if card["actions"]:
        lines.append("")
        lines.append("■ 오늘 할 일")
        for i, a in enumerate(card["actions"], 1):
            lines.append(f"   {i}. {a}")

    if card["caveats"]:
        lines.append("")
        lines.append("■ 꼭 알아두실 것")
        for c in card["caveats"]:
            lines.append(f"   - {c}")

    return "\n".join(lines)


if __name__ == "__main__":
    demo_case = {
        "year": 2025, "coverage": "건강보험", "subscriber": "지역", "monthly_premium": 30000,
        "patient": {"age": 68, "relation": "어머니"},
        "annual_covered_self": 4200000,
        "visits": [{"kind": "입원", "covered_self": 1800000, "noncovered": 500000, "date": "2025-11-20"}],
        "diagnosis": "폐렴", "last_visit_date": "2025-11-20", "household_size": 2,
    }
    print(render(analyze(demo_case)))
