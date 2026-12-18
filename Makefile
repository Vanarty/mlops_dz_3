CONFIG ?= baseline
CONCURRENCY ?= 1
LOCAL_LLM ?= 0
RESULTS_DIR ?= results/llm
COMPOSE = docker compose

ifeq ($(LOCAL_LLM),1)
COMPOSE = docker compose -f docker-compose.yml -f compose.local.yml --profile local-model
endif

up:
	CONFIG_PATH=config/$(CONFIG).yaml $(COMPOSE) up -d --build --wait --wait-timeout 1800

down:
	$(COMPOSE) down

clean:
	docker compose down --volumes --remove-orphans

health:
	$(COMPOSE) exec -T runner python scripts/healthcheck.py

seed:
	$(COMPOSE) exec -T agent python -m nimbus.seed

test:
	docker compose up -d --build --wait postgres
	docker compose run --rm --no-deps -e ALLOW_PROCESS_RESTART=0 -e CONFIG_PATH=config/test.yaml -e LLM_API_KEY= agent python -m pytest -q

switch:
	CONFIG_PATH=config/$(CONFIG).yaml $(COMPOSE) up -d --no-deps --force-recreate --wait agent

eval: up
	$(COMPOSE) exec -T runner python scripts/eval_runner.py --require-llm --config config/$(CONFIG).yaml --cases data/cases_eval.jsonl --attempts 2 --out "$(RESULTS_DIR)/eval/$(CONFIG)"
	$(COMPOSE) exec -T runner python scripts/eval_runner.py --require-llm --config config/$(CONFIG).yaml --cases data/cases_custom.jsonl --attempts 2 --out "$(RESULTS_DIR)/custom/$(CONFIG)"

dev: up
	$(COMPOSE) exec -T runner python scripts/eval_runner.py --require-llm --config config/$(CONFIG).yaml --cases data/cases_dev.jsonl --attempts 1 --out "$(RESULTS_DIR)/dev/$(CONFIG)"

load: up
	$(COMPOSE) exec -T runner python scripts/load_runner.py --require-llm --config config/$(CONFIG).yaml --concurrency $(CONCURRENCY) --out "$(RESULTS_DIR)/load/$(CONFIG)"

.PHONY: up down clean health seed test switch eval dev load
