package config

import (
	"reflect"
	"testing"
)

// Sin REDIS_SENTINEL_ADDRS la configuración conserva el modo de una sola
// instancia: RedisURL con su valor y la lista de Sentinels vacía.
func TestLoadSinSentinel(t *testing.T) {
	c, err := Load(env(map[string]string{"JWT_SECRET": goodSecret}))
	if err != nil {
		t.Fatal(err)
	}
	if len(c.RedisSentinelAddrs) != 0 {
		t.Errorf("RedisSentinelAddrs = %q, se esperaba vacía", c.RedisSentinelAddrs)
	}
	if c.RedisMasterName != "mymaster" {
		t.Errorf("RedisMasterName = %q, se esperaba el valor por defecto mymaster", c.RedisMasterName)
	}
}

// Con REDIS_SENTINEL_ADDRS la lista se divide y recorta igual que las demás
// listas separadas por coma; REDIS_MASTER_NAME sobrescribe el nombre del
// primario vigilado por los Sentinels.
func TestLoadConSentinel(t *testing.T) {
	c, err := Load(env(map[string]string{
		"JWT_SECRET":           goodSecret,
		"REDIS_SENTINEL_ADDRS": "sentinel-1:26379, sentinel-2:26379 ,sentinel-3:26379",
		"REDIS_MASTER_NAME":    "tint-primary",
	}))
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"sentinel-1:26379", "sentinel-2:26379", "sentinel-3:26379"}
	if !reflect.DeepEqual(c.RedisSentinelAddrs, want) {
		t.Errorf("RedisSentinelAddrs = %q, se esperaba %q", c.RedisSentinelAddrs, want)
	}
	if c.RedisMasterName != "tint-primary" {
		t.Errorf("RedisMasterName = %q, se esperaba tint-primary", c.RedisMasterName)
	}
}
