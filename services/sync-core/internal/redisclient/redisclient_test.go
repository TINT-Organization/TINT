package redisclient

import (
	"testing"
	"time"

	"github.com/HanamDavid/tint-monorepo/services/sync-core/internal/config"
)

// Sin Sentinels configurados, Build interpreta REDIS_URL y produce un cliente
// de una sola instancia: conserva el comportamiento previo a R3.
func TestBuildSingleNode(t *testing.T) {
	rdb, err := Build(config.Config{RedisURL: "redis://redis:6379/2"})
	if err != nil {
		t.Fatal(err)
	}
	defer rdb.Close()
	opt := rdb.Options()
	if opt.Addr != "redis:6379" {
		t.Errorf("Addr = %q, se esperaba redis:6379", opt.Addr)
	}
	if opt.DB != 2 {
		t.Errorf("DB = %d, se esperaba 2", opt.DB)
	}
}

// Con Sentinels configurados, Build arma un cliente en modo conmutación por
// error: pregunta al Sentinel por el primario del nombre dado. No hace I/O.
func TestBuildSentinel(t *testing.T) {
	rdb, err := Build(config.Config{
		RedisSentinelAddrs: []string{"sentinel-1:26379", "sentinel-2:26379", "sentinel-3:26379"},
		RedisMasterName:    "tint-primary",
	})
	if err != nil {
		t.Fatal(err)
	}
	defer rdb.Close()
	// El cliente de conmutación consulta por nombre, no por una dirección fija.
	opt := rdb.Options()
	if opt.Addr == "redis:6379" {
		t.Errorf("Addr = %q, no debería ser la dirección directa en modo Sentinel", opt.Addr)
	}
}

// En modo Sentinel, Build reutiliza las credenciales y la base de datos de
// REDIS_URL: los Sentinels solo resuelven la dirección del primario.
func TestBuildSentinelConCredenciales(t *testing.T) {
	rdb, err := Build(config.Config{
		RedisURL:           "redis://user:pass@ignored:6379/3",
		RedisSentinelAddrs: []string{"sentinel-1:26379"},
		RedisMasterName:    "tint-primary",
	})
	if err != nil {
		t.Fatal(err)
	}
	defer rdb.Close()
	opt := rdb.Options()
	if opt.DB != 3 {
		t.Errorf("DB = %d, se esperaba 3 heredado de REDIS_URL", opt.DB)
	}
	if opt.Password != "pass" {
		t.Errorf("Password no heredado de REDIS_URL")
	}
}

// Una REDIS_URL inválida en modo Sentinel también es un error de arranque.
func TestBuildSentinelURLInvalida(t *testing.T) {
	_, err := Build(config.Config{
		RedisURL:           "://mal",
		RedisSentinelAddrs: []string{"sentinel-1:26379"},
		RedisMasterName:    "tint-primary",
	})
	if err == nil {
		t.Fatal("se esperaba error con REDIS_URL inválida en modo Sentinel")
	}
}

// Una URL inválida es un error de arranque, no un pánico silencioso.
func TestBuildURLInvalida(t *testing.T) {
	if _, err := Build(config.Config{RedisURL: "://mal"}); err == nil {
		t.Fatal("se esperaba error con una REDIS_URL inválida")
	}
}

// En modo Sentinel, el nombre del primario es obligatorio: sin él el cliente
// no sabría qué primario pedir.
func TestBuildSentinelSinNombre(t *testing.T) {
	if _, err := Build(config.Config{RedisSentinelAddrs: []string{"sentinel-1:26379"}}); err == nil {
		t.Fatal("se esperaba error sin REDIS_MASTER_NAME en modo Sentinel")
	}
}

// En modo Sentinel, el cliente acorta el fallo tras la conmutación (R3, ADR 0037):
// un marcado o un comando contra el primario caído no debe costar los segundos
// del timeout por defecto. Fija DialTimeout corto y reintentos acotados para
// que, mientras Sentinel promueve y el pool se reconstruye, cada intento falle
// rápido y se reintente contra el primario nuevo. No afecta la operación normal
// (el camino caliente no reintenta ni redial salvo fallo de conexión).
func TestBuildSentinelAfinaConmutacion(t *testing.T) {
	rdb, err := Build(config.Config{
		RedisSentinelAddrs: []string{"sentinel-1:26379"},
		RedisMasterName:    "tint-primary",
	})
	if err != nil {
		t.Fatal(err)
	}
	defer rdb.Close()
	opt := rdb.Options()
	if opt.DialTimeout <= 0 || opt.DialTimeout > time.Second {
		t.Errorf("DialTimeout = %v, se esperaba corto (<= 1s) para fallar rápido tras la conmutación", opt.DialTimeout)
	}
	if opt.MaxRetries < 1 {
		t.Errorf("MaxRetries = %d, se esperaba >= 1 para reintentar contra el primario nuevo", opt.MaxRetries)
	}
	if opt.MinRetryBackoff <= 0 || opt.MinRetryBackoff > 100*time.Millisecond {
		t.Errorf("MinRetryBackoff = %v, se esperaba un backoff pequeño", opt.MinRetryBackoff)
	}
}

// El cliente de una sola instancia conserva los valores por defecto de go-redis:
// el afinamiento de conmutación es solo del modo Sentinel.
func TestBuildSingleNodeSinAfinarTimeouts(t *testing.T) {
	rdb, err := Build(config.Config{RedisURL: "redis://redis:6379"})
	if err != nil {
		t.Fatal(err)
	}
	defer rdb.Close()
	// go-redis por defecto: DialTimeout 5s. No lo tocamos fuera de Sentinel.
	if rdb.Options().DialTimeout != 5*time.Second {
		t.Errorf("DialTimeout = %v, se esperaba el defecto 5s en una sola instancia", rdb.Options().DialTimeout)
	}
}
