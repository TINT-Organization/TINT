# Módulos Go: los servicios y el descubrimiento de servicios (ADR 0036: plugin de Caddy y registrador).
GO_SERVICES := services/sync-core services/social-core gateway/consul discovery/registrar
PY_SERVICES := services/media-worker services/analytics services/audit-log services/whip-ingest services/pg-sentinel
COVERAGE_MIN := 85

NODE_SERVICES := services/identity-api
CPP_SERVICES := services/voice-core

.PHONY: up down env-sync backup restore smoke-persistence failover-db db-rejoin smoke-replication test-all test-go test-python test-web test-node test-cpp test-stream smoke-stream load-stream load-voice e2e-voice observability health logs smoke-observability secrets smoke-secrets prototype-health e2e-stream e2e-system e2e-discovery test-android

# Arranque recomendado: completa .env con lo que falte de .env.example y reconstruye
# (tras un git pull, las imágenes viejas no tienen el código nuevo).
up: env-sync
	docker compose up -d --build

env-sync:
	python3 scripts/env_sync.py

# Respaldo y restauración de PostgreSQL, MongoDB, Redis y MinIO (DAT-06).
# make backup                       → backups/<fecha-hora>
# make restore BACKUP=backups/<...>  → detiene los servicios, restaura y los reanuda
backup:
	python3 scripts/data_backup.py backup

restore:
	python3 scripts/data_backup.py restore $(BACKUP)

# Persistencia en un proyecto aislado (no toca tu stack): recrear, respaldar/restaurar y down -v.
smoke-persistence:
	python3 scripts/persistence_smoke.py

# Hot Spare de PostgreSQL (escenario R1, ADR 0035).
# make failover-db [STIMULUS=lost|crash]  → mide RTO y RPO contra el stack arriba (exige RTO ≤ 10 s, RPO = 0)
# make db-rejoin NODE=postgres [CLONE=1]  → vuelve a unir un primario viejo como standby (pg_rewind;
#                                            con CLONE=1 BORRA los datos de ese nodo y lo clona)
# make smoke-replication                  → las dos pruebas en un proyecto aislado (no toca tu stack)
failover-db:
	python3 bench/db_failover.py --stimulus $${STIMULUS:-lost} --max-rto-s 10 --max-rpo-rows 0

db-rejoin:
	@test -n "$(NODE)" || (echo "Uso: make db-rejoin NODE=postgres|postgres-replica [CLONE=1]" && exit 1)
	docker compose stop $(NODE)
	docker compose run --rm --no-deps $(NODE) rejoin $(if $(CLONE),--clone,)
	docker compose up -d --no-deps $(NODE)

smoke-replication:
	python3 scripts/replication_smoke.py

down:
	docker compose down

test-all: test-go test-python test-web test-node test-cpp test-stream

test-go:
	@for svc in $(GO_SERVICES); do \
		echo "==> $$svc"; \
		(cd $$svc && go test -race -coverprofile=coverage.out ./... && \
		 ../../scripts/check-go-coverage.sh coverage.out $(COVERAGE_MIN)) || exit 1; \
	done

test-python:
	@for svc in $(PY_SERVICES); do \
		echo "==> $$svc"; \
		(cd $$svc && \
		 if [ -f .venv/bin/activate ]; then . .venv/bin/activate; fi && \
		 python3 -m pytest --cov=src --cov-fail-under=$(COVERAGE_MIN)) || exit 1; \
	done

test-web:
	cd apps/web && npm ci && npx vitest run --coverage

test-node:
	@for svc in $(NODE_SERVICES); do \
		echo "==> $$svc"; \
		(cd $$svc && npm ci && npm run typecheck && npx vitest run --coverage) || exit 1; \
	done

# C++: compila con cobertura, corre ctest y exige ≥ 85 % de líneas en src/ (gcovr).
test-cpp:
	@for svc in $(CPP_SERVICES); do \
		echo "==> $$svc"; \
		(cd $$svc && cmake -S . -B build-cov -G Ninja -DCMAKE_BUILD_TYPE=Debug -DVOICE_COVERAGE=ON && \
		 cmake --build build-cov && ctest --test-dir build-cov --output-on-failure && \
		 gcovr --root . --filter src/ --exclude src/main.cpp build-cov --fail-under-line $(COVERAGE_MIN)) || exit 1; \
	done

# stream-core (C++ SFU): libdatachannel no está empaquetada, así que todo corre en su imagen dev
# (como en CI). Para las pruebas de integración con Redis: STREAM_TEST_REDIS_URL=redis://host:6379.
STREAM_DEV := tint-stream-dev
test-stream:
	docker build --target dev -t $(STREAM_DEV) services/stream-core
	docker run --rm --user $$(id -u):$$(id -g) --network host -e STREAM_TEST_REDIS_URL -v $(PWD)/services/stream-core:/src -w /src $(STREAM_DEV) \
	  bash -euo pipefail -c 'clang-format --dry-run --Werror $$(find src tests -name "*.cpp" -o -name "*.hpp") && \
	    cmake -S . -B build-cov -G Ninja -DCMAKE_BUILD_TYPE=Debug -DSTREAM_COVERAGE=ON && cmake --build build-cov && \
	    ctest --test-dir build-cov --output-on-failure && \
	    gcovr --root . --filter src/ --exclude src/main.cpp --gcov-ignore-errors=no_working_dir_found --gcov-ignore-parse-errors=negative_hits.warn_once_per_file build-cov --fail-under-line $(COVERAGE_MIN)'

# Prueba rápida contra stream-core levantado (docker compose up -d stream-core).
smoke-stream:
	JWT_AUDIENCE=tint:stream python3 -I services/stream-core/scripts/smoke.py --url http://localhost:8086 --secret $${JWT_SECRET:-$$(grep -E '^JWT_SECRET=' .env 2>/dev/null | cut -d= -f2-)}

# Spike S2: publicador VP8 simulcast + VIEWERS bots WHEP (libdatachannel) contra stream-core en :8086.
# Si no está arriba, levanta redis + stream-core con compose y los baja al terminar. VIEWERS=50 DURATION=30.
load-stream:
	services/stream-core/loadtest/run.sh

# Carga de la señalización de voz (k6 en Docker contra voice-core en :8085).
load-voice:
	docker run --rm --network host -v $(PWD)/services/voice-core/loadtest:/lt:ro grafana/k6:0.54.0 run \
	  -e BASE_URL=ws://localhost:8085 -e JWT_SECRET=$${JWT_SECRET:-$$(grep -E '^JWT_SECRET=' .env 2>/dev/null | cut -d= -f2-)} \
	  -e JWT_AUDIENCE=tint:voice -e VUS=$${VUS:-50} -e DURATION=$${DURATION:-20s} /lt/voice.js

# E2E de la voz con dos Chromium reales (ruta libre y solo TURN). Requiere la web, voice-core y coturn.
e2e-voice:
	services/voice-core/e2e/run.sh

# E2E de la transmisión en vivo con Chromium real (spike S1, TTFF, glass-to-glass, audio, relay y gracia).
# Levanta su propio entorno aislado (Redis, stream-core de este árbol, la web y coturn) y lo borra al terminar.
e2e-stream:
	services/stream-core/e2e/run.sh

# E2E del sistema completo con Chromium real por https://localhost (gateway): login con el Firebase
# Auth Emulator, watch party (subida, invitada, sincronía, chat, encuesta, trivia, KPIs) y live
# (WHIP/WHEP, chat, encuesta, trivia, voz en escenario, fin del evento). Necesita `make up`.
e2e-system:
	scripts/e2e/run.sh

# Descubrimiento de servicios (ADR 0036, R2): levanta un stack reducido y aislado (proyecto propio,
# sin puertos que choquen con `make up`) y mide por la entrada real, con tráfico constante, cuánto
# tarda una réplica nueva en recibir tráfico, cuánto una caída en salir de la rotación y que una
# caída de Consul no corte el servicio; además comprueba las ACL. Lo borra al terminar.
e2e-discovery:
	python3 bench/discovery.py

# Observabilidad (OPS-04)
observability:
	python3 -m pytest gateway/tests/test_observability.py -q
	docker compose config -q
	docker compose -f docker-compose.yml -f docker-compose.production.yml config -q

health:
	docker compose ps

logs:
	docker compose logs -f --tail=100

smoke-observability:
	python3 scripts/observability_smoke.py

# Secretos por entorno (OPS-05, ADR 0022)
secrets:
	python3 -m unittest discover -s gateway/tests -v
	docker compose config -q
	docker compose -f docker-compose.yml -f docker-compose.production.yml config -q

smoke-secrets:
	python3 scripts/secrets_smoke.py

# Instrucciones de ejecucion del prototipo (OPS-06, ADR 0023)
prototype-health: health
	@echo Verificando gateway /healthz...
	@curl -sk https://localhost/healthz || true
# Aparte de test-all: exige JDK 17 y el Android SDK (JAVA_HOME y ANDROID_HOME) y un google-services.json
# (el real o app/google-services.json.example). Ver apps/android/README.md.
test-android:
	cd apps/android && ./gradlew testDebugUnitTest koverVerifyDebug
