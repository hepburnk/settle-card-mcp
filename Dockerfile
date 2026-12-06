# 정산 기준 MCP 서버 — 표준 라이브러리만 쓰므로 의존성 설치가 없다(이미지가 가볍다)
FROM python:3.12-slim

WORKDIR /app
COPY engine.py rulebook.json mcp_server.py /app/

ENV HOST=0.0.0.0 \
    PORT=8080 \
    MCP_PATH=/mcp \
    PYTHONUNBUFFERED=1

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=2).status==200 else 1)"

CMD ["python3", "mcp_server.py"]
