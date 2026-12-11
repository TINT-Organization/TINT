#!/bin/sh
# Arranque de un nodo del Hot Spare de PostgreSQL (escenario R1, ADR 0035). Lo usan los dos nodos,
# `postgres` y `postgres-replica`, que son simétricos: cualquiera puede ser el primario.
#
#   PG_BOOTSTRAP=initdb-or-clone (nodo 1): con el directorio de datos vacío clona el primario que
#     haya detrás de pg-router. Si no hay ninguno (primer arranque del sistema), la imagen oficial
#     hace initdb y este nodo nace primario.
#   PG_BOOTSTRAP=clone (nodo 2): con el directorio vacío espera a que haya un primario y lo clona.
#   Con datos, arranca tal cual: primario o standby según tenga standby.signal.
#
#   tint-pg-entrypoint rejoin          vuelve a unir un primario viejo como standby (pg_rewind).
#   tint-pg-entrypoint rejoin --clone  si pg_rewind no puede: BORRA los datos del nodo y clona.
#
# El standby sigue a `pg-router`, no a un nodo fijo: tras una conmutación sigue al primario nuevo.
set -eu

PGDATA=${PGDATA:-/var/lib/postgresql/data}
ROUTER=${PG_ROUTER_HOST:-pg-router}
NODE=${PG_NODE_NAME:?PG_NODE_NAME es obligatoria}
SLOT=$(printf '%s' "$NODE" | tr '-' '_')

log() {
  printf '{"level":"%s","service":"postgres","node":"%s","message":"%s"}\n' "$1" "$NODE" "$2"
}

if [ "$(id -u)" = 0 ]; then
  mkdir -p "$PGDATA"
  chown postgres:postgres "$PGDATA"
  chmod 700 "$PGDATA"
  exec su-exec postgres sh "$0" "$@"
fi

primary_ready() {
  pg_isready -h "$ROUTER" -p 5432 -t 2 -q
}

admin_sql() {
  PGPASSWORD="$POSTGRES_PASSWORD" psql -h "$ROUTER" -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
    -v ON_ERROR_STOP=1 -qtAc "$1"
}

replication_conninfo() {
  printf 'host=%s port=5432 user=replicator password=%s application_name=%s' \
    "$ROUTER" "$REPLICATION_PASSWORD" "$NODE"
}

clone() {
  log info "clonando el primario con pg_basebackup"
  # Un slot inactivo con el mismo nombre (de un clon anterior de este nodo) se recrea.
  admin_sql "SELECT pg_drop_replication_slot(slot_name) FROM pg_replication_slots
             WHERE slot_name = '$SLOT' AND NOT active" >/dev/null
  pg_basebackup -d "$(replication_conninfo)" -D "$PGDATA" -X stream \
    --create-slot --slot "$SLOT" --write-recovery-conf --checkpoint=fast
  log info "clon listo: arranca como standby"
}

wait_primary() {
  tries=0
  until primary_ready; do
    tries=$((tries + 1))
    if [ "$tries" -ge 150 ]; then
      log error "no hay primario detrás de $ROUTER tras 5 minutos"
      exit 1
    fi
    sleep 2
  done
}

rejoin() {
  if [ ! -s "$PGDATA/PG_VERSION" ]; then
    log error "sin datos: arranca el nodo y se clonará solo"
    exit 1
  fi
  primary_ready || { log error "no hay primario detrás de $ROUTER"; exit 1; }
  if [ "${1:-}" = "--clone" ]; then
    log warn "borrando los datos de este nodo para clonar el primario"
    find "$PGDATA" -mindepth 1 -delete
    clone
    return
  fi
  # El nodo debe estar detenido (make db-rejoin lo para antes). Tras un SIGKILL queda un
  # postmaster.pid con el PID 1, que en este contenedor es este script: pg_rewind creería que
  # PostgreSQL sigue corriendo y no haría la recuperación previa.
  rm -f "$PGDATA/postmaster.pid"
  # Tras una caída, pg_rewind haría la recuperación en modo single-user sin `-c wal_log_hints=on`
  # (el ajuste va en la línea de comandos) y luego se negaría a seguir. Se hace aquí, con el ajuste.
  log info "recuperación previa (single-user) con wal_log_hints=on"
  postgres --single -D "$PGDATA" -c wal_log_hints=on -c hba_file=/etc/postgresql/pg_hba.conf \
    template1 </dev/null >/dev/null
  log info "pg_rewind contra el primario actual"
  pg_rewind -D "$PGDATA" --progress \
    --source-server="host=$ROUTER port=5432 user=$POSTGRES_USER password=$POSTGRES_PASSWORD dbname=$POSTGRES_DB"
  admin_sql "SELECT pg_create_physical_replication_slot('$SLOT')
             WHERE NOT EXISTS (SELECT 1 FROM pg_replication_slots WHERE slot_name = '$SLOT')" >/dev/null
  # pg_rewind copió postgresql.auto.conf del primario: la última línea de cada ajuste gana.
  cat >>"$PGDATA/postgresql.auto.conf" <<EOF
primary_conninfo = '$(replication_conninfo)'
primary_slot_name = '$SLOT'
EOF
  touch "$PGDATA/standby.signal"
  log info "nodo unido como standby: arráncalo con docker compose start $NODE"
}

if [ "${1:-}" = "rejoin" ]; then
  shift
  rejoin "$@"
  exit 0
fi

if [ ! -s "$PGDATA/PG_VERSION" ]; then
  case "${PG_BOOTSTRAP:-initdb-or-clone}" in
    clone)
      wait_primary
      clone
      ;;
    initdb-or-clone)
      if primary_ready; then clone; fi
      ;;
    *)
      log error "PG_BOOTSTRAP inválido: ${PG_BOOTSTRAP}"
      exit 1
      ;;
  esac
fi

exec docker-entrypoint.sh "$@"
