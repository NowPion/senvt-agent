COMPOSE := docker compose -f deploy/docker-compose.dev.yml
BACKEND := cd backend && uv run --frozen
FRONTEND := pnpm --dir frontend

.PHONY: help install backend worker frontend infra-status dev-infra-up dev-infra-down backend-test-docker backend-test frontend-test frontend-build
help:
	@printf '%s\n' '开发环境使用根目录 .env，首次启动参考 .env.example' \
	  '  make install          安装锁定的前后端依赖' \
	  '  make infra-status     查看本机 Docker 中间件状态' \
	  '  make backend          启动本机 API (8000)' \
	  '  make worker           分离模式下独立启动巡检、采集、调度和通知' \
	  '  make frontend         启动本机控制台 (5173)' \
	  '  make backend-test-docker  在临时 PostgreSQL 中运行 pytest，结束后自动清理' \
	  '  make backend-test     使用独立的 TEST_DATABASE_URL 运行 pytest' \
	  '  make frontend-test    运行 Vitest' \
	  '  make frontend-build   检查类型并打包控制台' \
	  '  make dev-infra-up     新环境可选，启动本项目监控及独立 PostgreSQL、Redis' \
	  '  make dev-infra-down   停止上项服务并保留数据卷'

install:
	cd backend && uv sync --frozen
	$(FRONTEND) install --frozen-lockfile

backend:
	$(BACKEND) uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload

worker:
	$(BACKEND) python -m app.worker

frontend:
	$(FRONTEND) dev --host 127.0.0.1

infra-status:
	@docker ps --format '{{.Image}}\t{{.Status}}\t{{.Ports}}' | grep -Ei 'postgres|pgvector|redis|prometheus|alertmanager'

dev-infra-up:
	$(COMPOSE) --profile standalone up -d

dev-infra-down:
	$(COMPOSE) --profile standalone down

backend-test-docker:
	bash backend/scripts/test-docker.sh $(TESTS)

backend-test:
	$(BACKEND) pytest -q $(TESTS)

frontend-test:
	$(FRONTEND) test $(TESTS)

frontend-build:
	$(FRONTEND) build
