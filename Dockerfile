FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py endpoints.json .

# Порт HTTP-режима; по нему Traefik и другие reverse proxy находят контейнер
EXPOSE 8000

# stdio — для локальных клиентов (Claude Desktop и т.п.):
#   docker run --rm -i -e OZON_CLIENT_ID -e OZON_API_KEY ozon-seller-mcp
# streamable-http — для удалённых клиентов:
#   docker run --rm -p 8000:8000 -e OZON_CLIENT_ID -e OZON_API_KEY ozon-seller-mcp \
#     --transport streamable-http --host 0.0.0.0 --port 8000
ENTRYPOINT ["python", "server.py"]
