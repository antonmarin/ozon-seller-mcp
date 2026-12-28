SHELL = /bin/sh
.DEFAULT_GOAL=help
GOOS=$(shell uname -s | tr '[:upper:]' '[:lower:]')

# --- конфигурация ---
# .env подтягивается автоматически; создайте его из .env.example, если ещё нет
ifneq (,$(wildcard .env))
include .env
endif

# Имя образа: используется и локально, и для публикации (Docker Hub или приватный реестр)
IMAGE_TAG?=antonmarin/ozon-seller-mcp:latest
PORT?=8000
# URL для make verify: прямой порт контейнера или публичный адрес за reverse proxy
#   make verify MCP_URL=https://mcp.example.com/mcp
MCP_URL?=http://127.0.0.1:$(PORT)/mcp

.PHONY: help
help: #? показать список команд
	@printf "\e[34;01mAvailable targets\033[0m\n"
	@awk '/^@?[a-zA-Z\-_0-9]+:/ { \
		nb = sub( /^#\? /, "", helpMsg ); \
		if(nb == 0) { \
			helpMsg = $$0; \
			nb = sub( /^[^:]*:.* #\? /, "", helpMsg ); \
		} \
		if (nb) \
			printf "\033[1;31m%-" width "s\033[0m %s\n", $$1, helpMsg; \
	} \
	{ helpMsg = $$0 }' \
	$(MAKEFILE_LIST) | column -ts:

# decorations
COLOR_NONE="\\033[0m"
COLOR_BLUE="\\033[34m"
COLOR_CYAN="\\033[36m"
COLOR_GREEN="\\033[32m"
COLOR_YELLOW="\\033[33m"
COLOR_ORANGE="\\033[43m"
COLOR_RED="\\033[31m"

# execute helpers

# PLATFORM — архитектура для локального образа; по умолчанию под сервер (amd64)
# (сборка через QEMU эмуляцию: на Docker Desktop работает из коробки,
#  на Linux-хосте может понадобиться docker run --privileged tonistiigi/binfmt --install amd64)
PLATFORM?=linux/amd64

build: #? собрать локальный образ под PLATFORM (по умолчанию linux/amd64 — под сервер) + scout
	docker buildx build --platform $(PLATFORM) -t $(IMAGE_TAG) --load .
	docker scout recommendations $(IMAGE_TAG)

PUBLIC_IMAGE_TAG=$(DOCKER_REPO_HOST)/$(IMAGE_TAG)
publish: #? собрать и запушить multi-arch образ (amd64+arm64) через buildx; DOCKER_REPO_* — из .env
	@echo $(DOCKER_REPO_PASS) | docker login -u $(DOCKER_REPO_LOGIN) --password-stdin $(DOCKER_REPO_HOST)
	docker buildx build --platform linux/amd64,linux/arm64 -t $(PUBLIC_IMAGE_TAG) --push .

# --- запуск ---

run: #? stdio-режим для локальных клиентов: Claude Desktop, Cursor (данные из .env)
	docker run --rm -i -e OZON_CLIENT_ID=$(OZON_CLIENT_ID) -e OZON_API_KEY=$(OZON_API_KEY) $(IMAGE_TAG)

token: #? сгенерировать новый MCP_API_KEY и подсказать, как добавить в .env
	@printf '\e[33mНовый MCP_API_KEY:\033[0m %s\n' $(shell openssl rand -hex 32 2>/dev/null)
	@echo "Добавьте в .env строку: MCP_API_KEY=<токен>  затем: make up"

# --- проверки ---

check: #? проверить ключи и связь с Ozon (реальный вызов /v1/seller/info)
	docker run --rm -e OZON_CLIENT_ID=$(OZON_CLIENT_ID) -e OZON_API_KEY=$(OZON_API_KEY) $(IMAGE_TAG) --check

verify: #? smoke-тест HTTP-сервера: без токена 401, с токеном 200 (URL задаётся MCP_URL, по умолчанию 127.0.0.1:$(PORT))
	@if [ -z '$(MCP_API_KEY)' ]; then echo 'MCP_API_KEY не задан — сгенерируйте его (make token) и добавьте в .env'; exit 1; fi
	@bash -c 'URL=$(MCP_URL); \
	BODY="{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"initialize\",\"params\":{\"protocolVersion\":\"2025-03-26\",\"capabilities\":{},\"clientInfo\":{\"name\":\"make\",\"version\":\"0\"}}}"; \
	code1=$$(curl -s -o /dev/null -w "%{http_code}" -X POST $$URL -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -d "$$BODY"); \
	code2=$$(curl -s -o /dev/null -w "%{http_code}" -X POST $$URL -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -H "Authorization: Bearer $(MCP_API_KEY)" -d "$$BODY"); \
	printf "без токена: %s (ожидается 401)\nс токеном:  %s (ожидается 200)\n" "$$code1" "$$code2"; \
	if [ "$$code1" = "401" ] && [ "$$code2" = "200" ]; then printf "\e[32;01mOK\033[0m\n"; else printf "\e[31;01mПРОВЕРКА НЕ ПРОЙДЕНА\033[0m\n"; exit 1; fi'

inspector: #? запустить MCP Inspector: интерактивная проверка всех 35 инструментов
	npx @modelcontextprotocol/inspector
