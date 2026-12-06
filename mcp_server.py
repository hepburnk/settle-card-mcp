#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「정산 기준」 원격 MCP 서버 — 병원비 정산 카드 규칙 엔진을 Streamable HTTP로 노출한다.

설계 메모
- 외부 라이브러리 없이 표준 라이브러리(http.server, json, hmac, ssl)만 쓴다. 기획서 3.3 「규칙 엔진 Python 표준 라이브러리만 사용」과 맞추기 위함.
- MCP Streamable HTTP(프로토콜 2025-06-18 / 2025-03-26 / 2024-11-05) 단일 엔드포인트.
  POST  /mcp   JSON-RPC 메시지(단건·배치) → application/json 한 건 또는 text/event-stream
  GET   /mcp   서버→클라이언트 스트림 미제공 → 405 (스펙 허용)
  DELETE/mcp   세션 없음(무상태) → 200
- 무상태로 둔다. Mcp-Session-Id를 발급하지 않으므로 세션 만료로 심사 중 호출이 끊기지 않는다.
- 인증은 헤더 API 키(X-API-Key 또는 Authorization: Bearer). 키가 없으면 인증 없이 뜬다(로컬 시험용).
- 로그에 대화 내용·진료 정보를 남기지 않는다. 메서드·도구 이름·응답 크기만 남긴다.

실행
  python3 mcp_server.py --port 8787 --path /mcp
  SETTLE_MCP_API_KEY=... python3 mcp_server.py            # 헤더 키 인증 켜기
  python3 mcp_server.py --certfile cert.pem --keyfile key.pem   # TLS 직접 서비스(리버스 프록시 권장)
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import ssl
import sys
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import engine  # noqa: E402

SERVER_NAME = "settle-card-rules"
SERVER_VERSION = "1.0.0"
SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]
LATEST_PROTOCOL = "2025-06-18"
MAX_BODY = 1_000_000  # 1MB
TOOL_TIMEOUT_MSG = "도구 실행에 실패했습니다. 입력 형식을 확인해 주세요."

INSTRUCTIONS = (
    "병원비 정산 카드의 규칙 엔진입니다. 금액·날짜·서류는 반드시 이 서버의 도구 결과만 인용하세요. "
    "값을 스스로 만들지 말고, 모르는 값은 범위와 조회 방법으로 돌려주세요. "
    "카드는 build_card가 돌려주는 card_text를 그대로 쓰면 6블록 형식이 유지됩니다. "
    "최종 금액은 공단이 확정하며, 이 도구는 신청·청구·전화를 대신하지 않습니다."
)

# ------------------------------------------------------------------ 도구 정의
_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "estimate_tier",
        "title": "소득분위 추정",
        "description": (
            "월 건강보험료와 가입자 구분으로 본인부담상한제 소득분위를 추정한다. "
            "확정이 아니라 추정이며, 보험료를 모르면 범위 계산으로 넘어가도록 tier를 비워 돌려준다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "monthly_premium": {"type": "integer", "description": "월 건강보험료(원). 모르면 넣지 않는다."},
                "subscriber": {"type": "string", "enum": ["직장", "지역", "피부양자"], "description": "건강보험 가입자 구분"},
                "year": {"type": "integer", "enum": [2025, 2026], "description": "진료 연도(2025 또는 2026)"},
            },
            "required": ["subscriber", "year"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "calc_cap_refund",
        "title": "상한액·환급액 계산",
        "description": (
            "연도·분위·연간 급여 본인부담금으로 본인부담상한제 상한액과 환급액을 계산한다. "
            "분위를 모르면 넣지 않는다 — 그때는 1~10분위 범위로 돌려준다. "
            "한 요양기관 납부액이 최고상한액을 넘으면 사전급여 확인 신호를 함께 돌려준다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "year": {"type": "integer", "enum": [2025, 2026]},
                "tier": {"type": "string", "enum": ["1", "2-3", "4-5", "6-7", "8", "9", "10"],
                         "description": "소득분위. 모르면 넣지 않는다."},
                "covered_self": {"type": "integer", "description": "연간 급여 본인부담금 합계(원)"},
                "nursing_over_120": {"type": "boolean", "description": "요양병원 120일 초과 입원 여부(기본 false)"},
                "max_single_facility": {"type": "integer",
                                        "description": "한 요양기관에서 낸 급여 본인부담금 중 가장 큰 금액(원). 사전급여 확인용. 모르면 넣지 않는다."},
            },
            "required": ["year", "covered_self"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "list_documents",
        "title": "낼 서류 목록",
        "description": "판정된 제도별로 낼 서류와 발급처를 돌려준다. 가족이 대리 신청하면 위임장·가족관계증명서를 더한다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["본인부담상한제", "본인부담금환급금", "재난적의료비", "산정특례", "실손보험"]},
                    "description": "해당하는 제도명 목록",
                },
                "proxy": {"type": "boolean", "description": "가족이 대리 신청하는 경우 true"},
            },
            "required": ["items"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "calc_deadlines",
        "title": "기한 날짜 계산",
        "description": (
            "퇴원일·확진일·안내문 수령일로 기한 날짜를 계산하고 근거 법령을 함께 돌려준다. "
            "날짜가 없으면 날짜를 만들지 않고, 필요한 입력과 규칙 문장만 돌려준다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": {"type": "string", "enum": ["본인부담상한제", "본인부담금환급금", "재난적의료비", "산정특례", "실손보험"]}},
                "last_visit_date": {"type": "string", "description": "퇴원일 또는 최종진료일 (YYYY-MM-DD)"},
                "diagnosis_date": {"type": "string", "description": "산정특례 확진일 (YYYY-MM-DD)"},
                "notice_received_date": {"type": "string", "description": "상한제 지급신청 안내문 수령일 (YYYY-MM-DD)"},
            },
            "required": ["items"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "find_channel",
        "title": "신청 창구 안내",
        "description": "제도별 신청 창구(앱 경로·누리집·전화번호·지사 방문 여부)를 돌려준다. 링크와 번호만 주고 전화를 대신 걸지 않는다.",
        "inputSchema": {
            "type": "object",
            "properties": {"item": {"type": "string", "enum": ["본인부담상한제", "본인부담금환급금", "재난적의료비", "산정특례", "실손보험"]}},
            "required": ["item"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "build_card",
        "title": "6블록 카드 생성(규칙 엔진 전체 실행)",
        "description": (
            "한 번에 카드 전체를 만든다. 위 5개 도구를 순서대로 부른 것과 같은 결과이며, "
            "6블록 본문(card_text)과 그 근거(blocks·numbers)를 함께 돌려준다. "
            "급여 본인부담금이 없으면 질문 카드(questions 최대 3개)만 돌려준다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "year": {"type": "integer", "enum": [2025, 2026], "description": "진료 연도(기본 2025)"},
                "covered_self": {"type": "integer", "description": "연간 급여 본인부담금 합계(원). 영수증의 '급여' 항목 합계."},
                "noncovered": {"type": "integer", "description": "연간 비급여 합계(원, 선택). 재난적의료비 본인부담의료비 총액에 더한다. 모르면 넣지 않는다."},
                "last_visit_date": {"type": "string", "description": "퇴원일 또는 최종진료일 (YYYY-MM-DD)"},
                "subscriber": {"type": "string", "enum": ["직장", "지역", "피부양자"]},
                "monthly_premium": {"type": "integer", "description": "월 건강보험료(원). 모르면 넣지 않는다."},
                "diagnosis": {"type": "string", "description": "진단명(선택). 예: 폐렴, 위암"},
                "diagnosis_date": {"type": "string", "description": "확진일 (YYYY-MM-DD, 선택)"},
                "notice_received_date": {"type": "string", "description": "상한제 안내문 수령일 (YYYY-MM-DD, 선택)"},
                "household_size": {"type": "integer", "description": "가구원 수(재난적의료비 기준금액, 기본 1)"},
                "assistance_type": {"type": "string", "enum": ["기초생활수급자", "차상위"], "description": "수급 자격(선택)"},
                "coverage": {"type": "string", "enum": ["건강보험", "자동차보험", "산업재해"], "description": "진료비 지불 주체(기본 건강보험)"},
                "proxy": {"type": "boolean", "description": "가족이 대리 신청하는 경우 true"},
                "nursing_over_120": {"type": "boolean", "description": "요양병원 120일 초과 입원 여부"},
                "single_facility_max": {"type": "integer", "description": "한 요양기관에서 낸 급여 본인부담금 중 최대액(원). 사전급여 판정용."},
                "patient": {
                    "type": "object",
                    "properties": {
                        "age": {"type": "integer"},
                        "relation": {"type": "string", "description": "예: 본인, 어머니, 아버지"},
                    },
                    "additionalProperties": False,
                },
            },
            "required": ["covered_self"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
]

_TOOL_NAMES = [t["name"] for t in _TOOLS]


# ------------------------------------------------------------------ 도구 실행
def _manwon(v: Optional[int]) -> str:
    if v is None:
        return "-"
    if v == 0:
        return "0원"
    if v < 10000:
        return f"{v:,}원"
    return f"{v // 10000:,}만 원"


def _doc_key(item: str) -> Optional[str]:
    return {
        "본인부담상한제": "상한제",
        "상한제": "상한제",
        "본인부담금환급금": "본인부담금환급금",
        "재난적의료비": "재난적의료비",
        "산정특례": "산정특례",
        "실손보험": "실손보험",
    }.get(item)


def tool_estimate_tier(args: Dict[str, Any], rb: Dict[str, Any]) -> Dict[str, Any]:
    year = int(args.get("year") or 2025)
    subscriber = args.get("subscriber")
    if subscriber not in ("직장", "지역", "피부양자"):
        raise ValueError("subscriber는 '직장', '지역', '피부양자' 중 하나여야 합니다.")
    premium = args.get("monthly_premium")
    premium = int(premium) if premium not in (None, "") else None
    info = engine.estimate_tier(premium, subscriber, rb, year)
    cap_low = engine.cap_for(year, "1", bool(args.get("nursing_over_120")), rb)
    cap_high = engine.cap_for(year, "10", bool(args.get("nursing_over_120")), rb)
    out = {
        "ok": True,
        "year": year,
        "subscriber": subscriber,
        "monthly_premium": premium,
        "tier": info.get("tier"),
        "basis": info.get("basis"),
        "provisional": info.get("provisional", False),
        "cap_range_won": [cap_low["cap"], cap_high["cap"]] if cap_low and cap_high else None,
        "next": "calc_cap_refund",
    }
    if info.get("tier") is None:
        out["note"] = "보험료를 몰라 분위를 정하지 않았습니다. calc_cap_refund에 tier 없이 넣으면 1~10분위 범위로 계산합니다."
    out["cite"] = (
        f"{subscriber} 월 보험료 {premium:,}원 → {info.get('tier')}분위 추정(확정 아님)"
        if premium and info.get("tier") else "분위 미정 — 범위로 계산"
    )
    return out


def tool_calc_cap_refund(args: Dict[str, Any], rb: Dict[str, Any]) -> Dict[str, Any]:
    year = int(args.get("year") or 2025)
    try:
        covered = int(args["covered_self"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("covered_self(연간 급여 본인부담금, 원)를 숫자로 넣어 주세요.")
    if covered < 0:
        raise ValueError("covered_self는 0 이상이어야 합니다.")
    tier = args.get("tier")
    nursing = bool(args.get("nursing_over_120"))
    if tier in ("", None):
        tier = None
    elif tier not in ("1", "2-3", "4-5", "6-7", "8", "9", "10"):
        raise ValueError("tier는 1, 2-3, 4-5, 6-7, 8, 9, 10 중 하나입니다.")

    out: Dict[str, Any] = {"ok": True, "year": year, "covered_self": covered,
                           "nursing_over_120": nursing, "next": "list_documents"}
    if tier:
        cap = engine.cap_for(year, tier, nursing, rb)
        if not cap:
            raise ValueError(f"{year}년 상한액 표가 없습니다(지원 연도: 2025, 2026).")
        refund = max(0, covered - cap["cap"])
        out.update({
            "tier": tier,
            "cap_won": cap["cap"],
            "refund_won": refund,
            "refund_kind": "확정 계산(분위 입력)",
            "status": "신청 대상" if refund > 0 else "이번 진료만으로는 0원",
            "reason": f"{year}년 {tier}분위 상한액 {_manwon(cap['cap'])}"
                      + ("(요양병원 120일 초과 기준)" if nursing else "")
                      + f", 연간 급여 본인부담금 {_manwon(covered)}",
            "source": cap["source"],
        })
    else:
        cap_low = engine.cap_for(year, "1", nursing, rb)["cap"]
        cap_high = engine.cap_for(year, "10", nursing, rb)["cap"]
        lo = max(0, covered - cap_high)
        hi = max(0, covered - cap_low)
        out.update({
            "tier": None,
            "cap_range_won": [cap_low, cap_high],
            "refund_range_won": [lo, hi],
            "refund_kind": "추정 범위(분위 미확인)",
            "status": "분위 확인 필요",
            "reason": f"연간 급여 본인부담금 {_manwon(covered)}, {year}년 상한액 {_manwon(cap_low)}~{_manwon(cap_high)}",
            "source": rb["cap_table"][str(year)]["source"],
            "note": "분위를 모르면 0원이라고 말하지 않습니다. 범위와 공단 앱 1분 조회를 함께 안내하세요.",
        })

    # 사전급여(한 요양기관 최고상한액 초과) 확인
    top = engine.highest_cap(year, rb)
    facility = args.get("max_single_facility")
    out["highest_cap_won"] = top
    if facility not in (None, ""):
        facility = int(facility)
        out["max_single_facility"] = facility
        if facility > top:
            out["prepaid_check"] = {
                "needed": True,
                "over_won": facility - top,
                "message": (f"한 요양기관에서 {_manwon(facility)}을 냈습니다. {year}년 최고상한액 {_manwon(top)}을 넘으면 "
                            f"병원이 초과분 {_manwon(facility - top)}을 공단에 직접 청구(사전급여)했어야 합니다. "
                            "이미 정산된 금액이면 사후환급 대상이 아닙니다."),
                "action": f"① 영수증의 실제 납부액이 {_manwon(top)} 이하인지 확인 ② 공단 1577-1000에 사전급여 적용 여부 문의",
            }
        else:
            out["prepaid_check"] = {"needed": False}
    return out


def tool_list_documents(args: Dict[str, Any], rb: Dict[str, Any]) -> Dict[str, Any]:
    items = args.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("items에 제도명 배열을 넣어 주세요(예: [\"본인부담상한제\", \"실손보험\"]).")
    proxy = bool(args.get("proxy"))
    groups: List[Dict[str, Any]] = []
    unknown: List[str] = []
    notes: List[str] = []
    for raw in items:
        key = _doc_key(str(raw))
        if not key:
            unknown.append(str(raw))
            continue
        docs = rb["documents"].get(key) or []
        if not docs:
            notes.append(f"{raw}: 서류 없이 조회·신청만 하는 제도입니다(같은 화면에서 조회).")
            continue
        entry = {"for": raw, "docs": [{"doc": d["doc"], "issuer": d["issuer"]} for d in docs]}
        if key == "상한제" and proxy:
            entry["docs"] += [{"doc": d["doc"], "issuer": d["issuer"]} for d in rb["documents"]["상한제_대리"]]
        groups.append(entry)
    out: Dict[str, Any] = {"ok": True, "groups": groups, "total_docs": sum(len(g["docs"]) for g in groups),
                           "proxy": proxy, "next": "calc_deadlines"}
    if unknown:
        out["unknown_items"] = unknown
    if notes:
        out["notes"] = notes
    return out


def tool_calc_deadlines(args: Dict[str, Any], rb: Dict[str, Any]) -> Dict[str, Any]:
    items = args.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("items에 제도명 배열을 넣어 주세요.")
    last_visit = args.get("last_visit_date")
    diag_date = args.get("diagnosis_date")
    notice = args.get("notice_received_date")
    for label, value in (("last_visit_date", last_visit), ("diagnosis_date", diag_date),
                         ("notice_received_date", notice)):
        if value:
            try:
                engine.date.fromisoformat(value)
            except ValueError:
                raise ValueError(f"{label}는 YYYY-MM-DD 형식이어야 합니다(받은 값: {value}).")
    rules = rb["deadlines"]
    out_rows: List[Dict[str, Any]] = []
    for raw in items:
        key = _doc_key(str(raw))
        if not key or key not in rules:
            out_rows.append({"item": raw, "due": None, "rule": None,
                             "note": "이 서버가 기한을 계산하지 않는 제도입니다. 보험사 약관을 확인하세요."})
            continue
        rule = rules[key]
        due: Optional[str] = None
        basis: Optional[str] = None
        if key == "재난적의료비":
            due = engine.due_after(last_visit, 180)
            basis = "last_visit_date"
        elif key == "산정특례":
            due = engine.due_after(diag_date, 30)
            basis = "diagnosis_date"
        elif key == "상한제":
            due = engine.due_after(notice, 365 * 3)
            basis = "notice_received_date"
        row = {"item": raw, "due": due, "rule": rule["rule"], "law": rule["law"], "needs": basis}
        if due is None:
            row["missing"] = basis
            row["note"] = "날짜를 알려주지 않아 날짜를 만들지 않았습니다. 위 입력을 받으면 그 날짜로 계산합니다."
        out_rows.append(row)
    kst = timezone(timedelta(hours=9))
    return {"ok": True, "deadlines": out_rows,
            "today_kst": datetime.now(kst).date().isoformat(),
            "next": "find_channel"}


def tool_find_channel(args: Dict[str, Any], rb: Dict[str, Any]) -> Dict[str, Any]:
    item = str(args.get("item") or "")
    key = _doc_key(item)
    if not key or key not in rb["channels"]:
        raise ValueError("item은 본인부담상한제·본인부담금환급금·재난적의료비·산정특례·실손보험 중 하나입니다.")
    chans = rb["channels"][key]
    out: Dict[str, Any] = {"ok": True, "item": item, "channels": chans, "next": "build_card"}
    contact = {
        "상한제": "국민건강보험공단 1577-1000 (평일 09:00~18:00)",
        "본인부담금환급금": "국민건강보험공단 1577-1000 (평일 09:00~18:00)",
        "재난적의료비": "국민건강보험공단 1577-1000 · 보건복지상담센터 129",
        "산정특례": "진료받은 병원 원무과 · 국민건강보험공단 1577-1000",
        "실손보험": "가입 보험사 고객센터",
    }[key]
    out["contact"] = contact
    out["no_call_note"] = "이 서버와 에이전트는 전화를 대신 걸지 않습니다. 사용자가 누를 번호와 경로만 안내합니다."
    return out


def _card_blocks(card: Dict[str, Any]) -> List[Dict[str, Any]]:
    """카드 딕셔너리를 기획서 3.1의 6블록 구조로 바꾼다."""
    blocks: List[Dict[str, Any]] = []
    if card.get("questions"):
        return [{"no": 0, "title": "확인할 값", "lines": list(card["questions"])}]

    conclusion = [card.get("verdict") or ""]
    if card.get("tier") and card["tier"].get("tier"):
        conclusion.append(f"분위 추정: {card['tier']['tier']} · 근거: {card['tier']['basis']}")
    else:
        conclusion.append("분위를 몰라 범위로 계산했습니다. 월 건강보험료를 알려주시면 확정액으로 좁혀 드립니다.")
    for p in card.get("pending") or []:
        conclusion.append(f"아직 모르는 값: {p}")
    blocks.append({"no": 1, "title": "한 줄 결론", "lines": [c for c in conclusion if c]})

    items = []
    for item in card.get("items") or []:
        amount = None
        if item.get("amount") is not None:
            amount = _manwon(item["amount"])
        elif item.get("amount_range"):
            lo, hi = item["amount_range"]
            amount = _manwon(lo) if lo == hi else f"{_manwon(lo)}~{_manwon(hi)}"
        items.append({
            "name": item["name"],
            "amount": amount,
            "amount_won": item.get("amount"),
            "amount_range_won": item.get("amount_range"),
            "status": item["status"],
            "reason": item["reason"],
            "action": item["action"],
        })
    blocks.append({"no": 2, "title": "받을 돈", "items": items})

    groups: Dict[str, List[Dict[str, str]]] = {}
    for doc in card.get("documents") or []:
        groups.setdefault(doc.get("for", "공통"), []).append({"doc": doc["doc"], "issuer": doc["issuer"]})
    blocks.append({"no": 3, "title": "낼 서류",
                   "groups": [{"for": k, "docs": v} for k, v in groups.items()]})
    blocks.append({"no": 4, "title": "지킬 기한", "deadlines": [
        {"item": d["item"], "due": d["due"], "rule": d["rule"], "law": d.get("law")}
        for d in card.get("deadlines") or []
    ]})
    blocks.append({"no": 5, "title": "오늘 할 일", "lines": list(card.get("actions") or [])})
    blocks.append({"no": 6, "title": "꼭 알아두실 것", "lines": list(card.get("caveats") or [])})
    return blocks


def _numbers(card: Dict[str, Any]) -> Dict[str, Any]:
    """에이전트가 인용해도 되는 숫자만 모은 화이트리스트. 이 밖의 금액은 만들지 말라는 기준."""
    allowed: Dict[str, Any] = {"year": card.get("year"), "amounts_won": {}, "dates": []}
    for item in card.get("items") or []:
        if item.get("amount") is not None:
            allowed["amounts_won"][item["name"]] = item["amount"]
        elif item.get("amount_range"):
            allowed["amounts_won"][item["name"]] = item["amount_range"]
    for d in card.get("deadlines") or []:
        if d.get("due"):
            allowed["dates"].append({"item": d["item"], "due": d["due"]})
    return allowed


def tool_build_card(args: Dict[str, Any], rb: Dict[str, Any]) -> Dict[str, Any]:
    try:
        covered = int(args["covered_self"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("covered_self(연간 급여 본인부담금, 원)를 숫자로 넣어 주세요.")
    case: Dict[str, Any] = {
        "year": int(args.get("year") or 2025),
        "coverage": args.get("coverage") or "건강보험",
        "subscriber": args.get("subscriber"),
        "monthly_premium": args.get("monthly_premium"),
        "annual_covered_self": covered,
        "noncovered": args.get("noncovered"),
        "last_visit_date": args.get("last_visit_date"),
        "diagnosis": args.get("diagnosis"),
        "diagnosis_date": args.get("diagnosis_date"),
        "notice_received_date": args.get("notice_received_date"),
        "household_size": int(args.get("household_size") or 1),
        "assistance_type": args.get("assistance_type"),
        "proxy": bool(args.get("proxy")),
        "nursing_over_120_days": bool(args.get("nursing_over_120")),
        "patient": args.get("patient") or {},
    }
    single = args.get("single_facility_max")
    if single not in (None, ""):
        case["visits"] = [{"kind": "합산", "covered_self": int(single),
                           "date": args.get("last_visit_date")}]
        # 연간 합계와 한 기관 최대액을 따로 유지한다
        case["annual_covered_self"] = covered
    card = engine.analyze(case, rb, allow_missing_date=True)
    out: Dict[str, Any] = {
        "ok": True,
        "mode": "questions" if card.get("questions") else "card",
        "title": card.get("title"),
        "verdict": card.get("verdict"),
        "tier": card.get("tier"),
        "questions": card.get("questions") or [],
        "pending": card.get("pending") or [],
        "blocks": _card_blocks(card),
        "numbers": _numbers(card),
        "card_text": engine.render(card),
        "caveats": card.get("caveats") or [],
        "sources": [
            {"name": "국민건강보험공단 2026년도 본인부담상한액 변경 안내(2026-01-06)", "url": "https://www.nhis.or.kr"},
            {"name": "국민건강보험법 제44조·제91조, 제47조 제3항", "url": "https://www.law.go.kr"},
            {"name": "재난적의료비 지원에 관한 법률 시행규칙 제2조", "url": "https://www.law.go.kr"},
        ],
    }
    if card.get("questions"):
        out["instruction"] = "카드를 만들지 마세요. questions만 질문 카드로 전달하고 금액을 쓰지 마세요."
    else:
        out["instruction"] = "card_text를 그대로 카드 본문으로 쓰세요. blocks·numbers 밖의 금액·날짜를 만들지 마세요."
    return out


HANDLERS = {
    "estimate_tier": tool_estimate_tier,
    "calc_cap_refund": tool_calc_cap_refund,
    "list_documents": tool_list_documents,
    "calc_deadlines": tool_calc_deadlines,
    "find_channel": tool_find_channel,
    "build_card": tool_build_card,
}


# ------------------------------------------------------------------ JSON-RPC
def _rpc_result(mid: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _rpc_error(mid: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": mid, "error": err}


def _tool_payload(payload: Dict[str, Any], is_error: bool = False) -> Dict[str, Any]:
    res: Dict[str, Any] = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                           "structuredContent": payload}
    if is_error:
        res["isError"] = True
    return res


def call_tool(params: Dict[str, Any], rb: Dict[str, Any], stats: Dict[str, Any]) -> Dict[str, Any]:
    name = params.get("name")
    args = params.get("arguments") or {}
    if name not in HANDLERS:
        return _rpc_error(None, -32602, f"Unknown tool: {name}", {"available": _TOOL_NAMES})
    if not isinstance(args, dict):
        return _tool_payload({"ok": False, "error": "arguments는 객체여야 합니다."}, is_error=True)
    try:
        payload = HANDLERS[name](args, rb)
        stats["tools"].append(name)
        return _tool_payload(payload)
    except ValueError as exc:                     # 입력 오류 — 모델이 고칠 수 있게 isError로 돌려준다
        stats["tools"].append(name + ":invalid")
        return _tool_payload({"ok": False, "error": str(exc),
                              "hint": "입력을 고쳐 다시 호출하세요. 값을 추측해 채우지 마세요."}, is_error=True)
    except Exception as exc:                      # 계산 오류 — 내부 정보는 숨긴다
        stats["tools"].append(name + ":error")
        stats["errors"].append(type(exc).__name__)
        return _tool_payload({"ok": False, "error": TOOL_TIMEOUT_MSG}, is_error=True)


def handle_message(msg: Any, rb: Dict[str, Any], stats: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """JSON-RPC 한 건 처리. 알림(notification)이면 None."""
    if not isinstance(msg, dict):
        return _rpc_error(None, -32600, "Invalid Request")
    mid = msg.get("id")
    is_notification = "id" not in msg
    if msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return None if is_notification else _rpc_error(mid, -32600, "Invalid Request")
    method = msg["method"]
    params = msg.get("params") or {}

    if method == "initialize":
        requested = (params.get("protocolVersion") or "").strip()
        version = requested if requested in SUPPORTED_PROTOCOLS else LATEST_PROTOCOL
        stats["client"] = (params.get("clientInfo") or {}).get("name")
        return _rpc_result(mid, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION,
                           "title": "정산 기준 (병원비 정산 카드 규칙 엔진)"},
            "instructions": INSTRUCTIONS,
        })
    if method in ("notifications/initialized", "notifications/cancelled", "initialized"):
        return None
    if method == "ping":
        return _rpc_result(mid, {})
    if method == "tools/list":
        return _rpc_result(mid, {"tools": _TOOLS})
    if method == "tools/call":
        result = call_tool(params, rb, stats)
        if "error" in result:                     # 도구 이름 오류는 JSON-RPC 오류로
            result["id"] = mid
            return result
        return _rpc_result(mid, result)
    if method in ("resources/list", "resources/templates/list"):
        return _rpc_result(mid, {"resources": [], "resourceTemplates": []} if "templates" in method
                           else {"resources": []})
    if method == "prompts/list":
        return _rpc_result(mid, {"prompts": []})
    if method in ("logging/setLevel", "notifications/roots/list_changed"):
        return None
    if is_notification:
        return None
    return _rpc_error(mid, -32601, f"Method not found: {method}")


# ------------------------------------------------------------------ HTTP
class MCPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SettleCardMCP/" + SERVER_VERSION

    # ---- 공통
    def log_message(self, fmt: str, *args: Any) -> None:  # 기본 액세스 로그는 남기지 않는다
        return

    def _write(self, status: int, body: bytes = b"", ctype: str = "application/json",
               extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        if body:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.close_connection = True

    def _json(self, status: int, payload: Any, extra: Optional[Dict[str, str]] = None) -> None:
        self._write(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json", extra)

    def _note(self, **kw: Any) -> None:
        srv = self.server
        srv.stats["requests"] += 1
        srv.stats.setdefault("log", [])
        srv.stats["log"].append(kw)
        del srv.stats["log"][:-200]

    def _authorized(self) -> bool:
        key = getattr(self.server, "api_key", None)
        if not key:
            return True
        provided = self.headers.get("X-API-Key") or ""
        auth = self.headers.get("Authorization") or ""
        if not provided and auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
        return bool(provided) and hmac.compare_digest(provided, key)

    def _path_ok(self) -> bool:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        return path == self.server.mcp_path.rstrip("/") or (self.server.allow_root and path == "/")

    def _accepts_sse(self) -> bool:
        accept = (self.headers.get("Accept") or "").lower()
        return "text/event-stream" in accept and "application/json" not in accept

    # ---- GET
    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/health":
            started = time.time() - self.server.started_at
            self._json(200, {"ok": True, "server": SERVER_NAME, "version": SERVER_VERSION,
                             "protocols": SUPPORTED_PROTOCOLS, "tools": _TOOL_NAMES,
                             "uptime_s": round(started, 1),
                             "requests": self.server.stats["requests"],
                             "time": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            return
        if self._path_ok():
            if not self._authorized():
                self._json(401, {"error": "unauthorized", "hint": "X-API-Key 또는 Authorization: Bearer 헤더가 필요합니다."},
                           {"WWW-Authenticate": 'Bearer realm="settle-card"'})
                return
            # 서버→클라이언트 스트림은 제공하지 않는다(스펙상 405 허용)
            self._json(405, {"error": "method_not_allowed",
                             "detail": "이 서버는 서버 발신 SSE 스트림을 제공하지 않습니다. POST로 요청하세요."},
                       {"Allow": "POST, DELETE"})
            self._note(method="GET", path="mcp", status=405)
            return
        if path == "/":
            body = ("정산 기준 MCP 서버 (settle-card-rules v%s)\n"
                    "POST %s  ·  GET /health\n" % (SERVER_VERSION, self.server.mcp_path))
            self._write(200, body.encode("utf-8"), "text/plain; charset=utf-8")
            return
        self._json(404, {"error": "not_found"})

    # ---- DELETE (무상태: 세션 종료 요청을 그대로 수락)
    def do_DELETE(self) -> None:  # noqa: N802
        if self._path_ok():
            if not self._authorized():
                self._json(401, {"error": "unauthorized"})
                return
            self._write(200, b"", "application/json")
            self._note(method="DELETE", path="mcp", status=200)
            return
        self._json(404, {"error": "not_found"})

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._write(204, b"", "text/plain",
                    {"Allow": "POST, GET, DELETE, OPTIONS",
                     "Access-Control-Allow-Origin": "*",
                     "Access-Control-Allow-Headers": "Content-Type, X-API-Key, Authorization, MCP-Protocol-Version, Mcp-Session-Id, Accept",
                     "Access-Control-Allow-Methods": "POST, GET, DELETE, OPTIONS"})

    # ---- POST
    def do_POST(self) -> None:  # noqa: N802
        if not self._path_ok():
            self._json(404, {"error": "not_found", "hint": f"POST {self.server.mcp_path} 로 보내세요."})
            return
        if not self._authorized():
            self._json(401, {"error": "unauthorized", "hint": "X-API-Key 또는 Authorization: Bearer 헤더가 필요합니다."},
                       {"WWW-Authenticate": 'Bearer realm="settle-card"'})
            self._note(method="POST", path="mcp", status=401)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "빈 요청"}})
            return
        if length > MAX_BODY:
            self._json(413, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "요청이 너무 큽니다."}})
            return
        raw = self.rfile.read(length)
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            self._note(method="POST", path="mcp", status=400)
            return

        srv = self.server
        batch = isinstance(msg, list)
        msgs = msg if batch else [msg]
        responses: List[Dict[str, Any]] = []
        tool_names: List[str] = []
        before = len(srv.stats["tools"])
        for m in msgs:
            if isinstance(m, dict) and m.get("method") == "tools/call":
                tool_names.append(str((m.get("params") or {}).get("name")))
            out = handle_message(m, srv.rulebook, srv.stats)
            if out is not None:
                responses.append(out)
        used = srv.stats["tools"][before:]

        if not responses:                       # 알림만 온 경우
            self._write(202, b"", "text/plain")
            self._note(method="POST", path="mcp", status=202, tools=used, bytes=len(raw))
            return

        body_payload: Any = responses if batch else responses[0]
        if self._accepts_sse():
            chunks = []
            for r in (responses if batch else [responses[0]]):
                chunks.append("event: message\ndata: " + json.dumps(r, ensure_ascii=False) + "\n\n")
            self._write(200, "".join(chunks).encode("utf-8"), "text/event-stream")
        else:
            self._write(200, json.dumps(body_payload, ensure_ascii=False).encode("utf-8"), "application/json")
        self._note(method="POST", path="mcp", status=200, tools=used, requested=tool_names, bytes=len(raw))


class MCPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, mcp_path: str = "/mcp", api_key: Optional[str] = None,
                 allow_root: bool = True):
        super().__init__(addr, handler)
        self.mcp_path = mcp_path
        self.api_key = api_key
        self.allow_root = allow_root
        self.rulebook = engine.load_rulebook()
        self.started_at = time.time()
        self.stats: Dict[str, Any] = {"requests": 0, "tools": [], "errors": [], "client": None, "log": []}


def build_server(host: str = "127.0.0.1", port: int = 8787, path: str = "/mcp",
                 api_key: Optional[str] = None) -> MCPServer:
    return MCPServer((host, port), MCPHandler, mcp_path=path, api_key=api_key)


def main() -> int:
    ap = argparse.ArgumentParser(description="정산 기준 MCP 서버 (Streamable HTTP)")
    ap.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8787")))
    ap.add_argument("--path", default=os.environ.get("MCP_PATH", "/mcp"))
    ap.add_argument("--api-key", default=os.environ.get("SETTLE_MCP_API_KEY"))
    ap.add_argument("--certfile", default=os.environ.get("TLS_CERT"))
    ap.add_argument("--keyfile", default=os.environ.get("TLS_KEY"))
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    srv = build_server(args.host, args.port, args.path, args.api_key)
    if args.certfile and args.keyfile:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(args.certfile, args.keyfile)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        scheme = "https"
    else:
        scheme = "http"
    if not args.quiet:
        print(f"[{SERVER_NAME}] {scheme}://{args.host}:{args.port}{args.path}  "
              f"auth={'header-api-key' if args.api_key else 'none'}  tools={len(_TOOLS)}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
