package redisclient

import (
	"testing"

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
