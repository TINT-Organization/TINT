// Package config resuelve la configuración de sync-core desde el entorno.
package config

import (
	"errors"
	"fmt"
	"strings"
	"time"
)

var (
	// ErrMissingSecret indica que no se configuró JWT_SECRET (o solo tiene espacios).
	ErrMissingSecret = errors.New("JWT_SECRET es obligatorio")
	// ErrWeakSecret indica un JWT_SECRET demasiado corto o de ejemplo: con él
	// cualquiera podría firmar tickets válidos. El error nunca lleva el valor.
	ErrWeakSecret = fmt.Errorf("JWT_SECRET inseguro: debe tener al menos %d bytes y no ser un valor de ejemplo", minSecretBytes)
	// ErrEmptyAudience indica JWT_AUDIENCE definida pero vacía.
	ErrEmptyAudience = errors.New("JWT_AUDIENCE está definida pero vacía")
)

const (
	// minSecretBytes: 256 bits, el tamaño de la salida de HMAC-SHA256.
	minSecretBytes = 32
	// defaultAudience es la audiencia propia de sync-core (ADR 0030).
	defaultAudience = "tint:sync"
)

// exampleSecretMarkers delatan secretos de ejemplo copiados de .env.example.
var exampleSecretMarkers = []string{"change-in-prod", "change-me", "changeme"}

// defaultOrigins acepta el servidor de Vite tanto en localhost como en
// 127.0.0.1: el navegador envía el Origin tal como se escribió la URL.
const defaultOrigins = "localhost:5173,127.0.0.1:5173"

// defaultMasterName es el nombre del primario que los Sentinels vigilan
// (R3, patrón Cluster). Coincide con el que se declara en la configuración
// de los Sentinels del docker-compose.
const defaultMasterName = "mymaster"

// Config agrupa la configuración del servicio.
type Config struct {
	Addr     string
	RedisURL string
	// RedisSentinelAddrs activa el modo Sentinel (R3): si tiene direcciones,
	// el cliente descubre el primario preguntando a estos Sentinels en lugar
	// de conectarse a RedisURL. Vacía = una sola instancia (comportamiento
	// previo).
	RedisSentinelAddrs []string
	// RedisMasterName es el nombre del primario vigilado por los Sentinels.
	RedisMasterName   string
	JWTSecret         string // compartido con identity-api (tokens HS256)
	JWTIssuer         string
	JWTAudience       string
	JWTLegacyAudience string        // audiencia aceptada durante la transición de ADR 0030; vacía = desactivada
	AllowedOrigins    []string      // patrones de host para el handshake WS
	RoomTTL           time.Duration // periodo de gracia de la sala (REQ-07)
	HandoffAfter      time.Duration // sin host durante este tiempo, se delega el control
}

// Load lee la configuración usando lookup (os.LookupEnv; inyectable en
// pruebas). Falla rápido si JWT_SECRET es inseguro o JWT_AUDIENCE está vacía.
func Load(lookup func(string) (string, bool)) (Config, error) {
	getenv := func(k string) string { v, _ := lookup(k); return v }
	audience := defaultAudience
	if raw, ok := lookup("JWT_AUDIENCE"); ok {
		if audience = strings.TrimSpace(raw); audience == "" {
			return Config{}, ErrEmptyAudience
		}
	}
	c := Config{
		Addr:               or(getenv("SYNC_CORE_ADDR"), ":8080"),
		RedisURL:           or(getenv("REDIS_URL"), "redis://localhost:6379"),
		RedisSentinelAddrs: splitList(getenv("REDIS_SENTINEL_ADDRS")),
		RedisMasterName:    or(getenv("REDIS_MASTER_NAME"), defaultMasterName),
		JWTSecret:          getenv("JWT_SECRET"),
		JWTIssuer:          or(getenv("JWT_ISSUER"), "tint-identity"),
		JWTAudience:        audience,
		JWTLegacyAudience:  strings.TrimSpace(getenv("JWT_LEGACY_AUDIENCE")),
		AllowedOrigins:     splitList(or(getenv("ALLOWED_ORIGINS"), defaultOrigins)),
		RoomTTL:            12 * time.Hour,
		HandoffAfter:       5 * time.Minute,
	}
	if err := checkSecret(c.JWTSecret); err != nil {
		return Config{}, err
	}
	for name, dst := range map[string]*time.Duration{"ROOM_TTL": &c.RoomTTL, "CONTROL_HANDOFF_AFTER": &c.HandoffAfter} {
		if err := duration(getenv(name), name, dst); err != nil {
			return Config{}, err
		}
	}
	return c, nil
}

// checkSecret rechaza un secreto vacío, corto o de ejemplo. Se mide recortado,
// pero el valor se usa tal cual para firmar, igual que en identity-api.
func checkSecret(secret string) error {
	secret = strings.TrimSpace(secret)
	if secret == "" {
		return ErrMissingSecret
	}
	if len(secret) < minSecretBytes {
		return ErrWeakSecret
	}
	lower := strings.ToLower(secret)
	for _, m := range exampleSecretMarkers {
		if strings.Contains(lower, m) {
			return ErrWeakSecret
		}
	}
	return nil
}

// duration interpreta una duración positiva opcional.
func duration(raw, name string, dst *time.Duration) error {
	if raw == "" {
		return nil
	}
	d, err := time.ParseDuration(raw)
	if err != nil || d <= 0 {
		return fmt.Errorf("%s inválido %q: debe ser una duración positiva", name, raw)
	}
	*dst = d
	return nil
}

func or(v, def string) string {
	if v == "" {
		return def
	}
	return v
}

func splitList(raw string) []string {
	var out []string
	for _, p := range strings.Split(raw, ",") {
		if p = strings.TrimSpace(p); p != "" {
			out = append(out, p)
		}
	}
	return out
}
