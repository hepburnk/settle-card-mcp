# 정산 기준 (settle-card-rules)

병원비 정산 카드의 규칙 엔진을 **MCP Streamable HTTP**로 노출하는 서버입니다.
퇴원 후 받을 돈·낼 서류·지킬 기한을 6블록 카드로 정리하며, **금액·날짜·서류는 서버 도구 결과만** 인용하도록 설계했습니다.
외부 패키지 없이 Python 3.9+ 표준 라이브러리만 사용합니다.

## 엔드포인트

| 경로 | 설명 |
|---|---|
| `POST /mcp` | MCP Streamable HTTP (JSON-RPC). 프로토콜 2025-06-18 / 2025-03-26 / 2024-11-05 |
| `GET /health` | 상태 확인(인증 없이 열림) |
| `GET /mcp` | 서버 발신 SSE 스트림 미제공 → 405 |

무상태(stateless) 서버입니다. 세션을 발급하지 않으며, 대화 내용·진료 정보를 저장하거나 로그에 남기지 않습니다.

## 도구 6개

| 도구 | 역할 |
|---|---|
| `estimate_tier` | 월 건강보험료·가입자 구분으로 소득분위 추정(확정 아님) |
| `calc_cap_refund` | 본인부담상한제 상한액·환급액 계산, 사전급여 확인 신호 |
| `list_documents` | 제도별 낼 서류·발급처(대리 신청 시 위임장·가족관계증명서 추가) |
| `calc_deadlines` | 퇴원일·확진일·안내문 수령일로 기한 계산(근거 법령 포함) |
| `find_channel` | 제도별 신청 창구·연락처(전화를 대신 걸지 않음) |
| `build_card` | 6블록 카드 전체 생성(`card_text`·`blocks`·`numbers`) |

## 환경변수

| 이름 | 기본값 | 설명 |
|---|---|---|
| `PORT` | `8080` | 수신 포트 |
| `HOST` | `0.0.0.0` | 바인드 주소 |
| `MCP_PATH` | `/mcp` | MCP 경로 |
| `SETTLE_MCP_API_KEY` | (없음) | 헤더 인증 키(`X-API-Key` 또는 `Authorization: Bearer`). 비우면 인증 없이 동작 |

## 실행

```bash
docker build -t settle-mcp .
docker run -p 8080:8080 --env-file .env settle-mcp
```

```bash
curl -s http://127.0.0.1:8080/health
curl -s -X POST http://127.0.0.1:8080/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -c 400
```

## 알려진 한계

- 계산만 합니다. 신청·청구·발송·저장 기능이 없고 개인정보를 받지 않습니다.
- 상한액 표는 2025·2026년 진료분만 있습니다. 그 밖의 연도는 오류로 돌려줍니다(추측 금지).
- 소득분위는 2025년 기준보험료 구간으로 추정하며, 2026년 진료분 분위는 2027년 정산 때 확정됩니다.
- 최종 금액은 국민건강보험공단이 확정합니다.

## 근거

- 국민건강보험법 제44조·제91조, 제47조 제3항
- 재난적의료비 지원에 관한 법률 시행규칙 제2조
- 국민건강보험공단 본인부담상한액 안내(2026년도 변경 안내)
