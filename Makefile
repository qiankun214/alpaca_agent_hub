# 常用命令入口。所有命令都基于 uv，不依赖系统级 Python。
UV ?= uv

.PHONY: help sync fmt lint test check run clean

help:            ## 列出可用目标
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*## "}{printf "  %-8s %s\n", $$1, $$2}'

sync:            ## 安装依赖与开发工具（含 http 可选依赖）
	$(UV) sync --all-extras

fmt:             ## 自动格式化并修复可自动修的 lint
	$(UV) run ruff format src tests
	$(UV) run ruff check --fix src tests

lint:            ## 只检查不改文件
	$(UV) run ruff check src tests
	$(UV) run ruff format --check src tests

test:            ## 只跑单元测试
	$(UV) run pytest -m "not integration"

check:           ## 提交前跑一遍：lint + 单测
	$(MAKE) lint
	$(MAKE) test

run:             ## 启动 hub（默认读 configs/hub.toml）
	$(UV) run alpaca_agent_hub run

clean:           ## 清掉缓存，不动 .venv
	rm -rf .pytest_cache .ruff_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
