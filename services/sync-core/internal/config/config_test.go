package config

import (
	"errors"
	"reflect"
	"strings"
	"testing"
	"time"
)

// goodSecret tiene 32 bytes y ningún marcador de secreto de ejemplo.
const goodSecret = "testsecrettestsecrettestsecretts"

// env simula os.LookupEnv: una clave presente con valor vacío cuenta como
// definida.
func env(m map[string]string) func(string) (string, bool) {
	return func(k string) (string, bool) { v, ok := m[k]; return v, ok }
}

func TestLoadDefaults(t *testing.T) {
	c, err := Load(env(map[string]string{"JWT_SECRET": goodSecret}))
	if err != nil {
		t.Fatal(err)
	}
	want := Config{
		Addr:              ":8080",
		RedisURL:          "redis://localhost:6379",
		RedisMasterName:   "mymaster",
		JWTSecret:         goodSecret,
		JWTIssuer:         "tint-identity",
		JWTAudience:       "tint:sync",                                  // audiencia propia (ADR 0030), nunca tint:room
		JWTLegacyAudience: "",                                           // vacía = sin audiencia legada (falla cerrado)
		AllowedOrigins:    []string{"localhost:5173", "127.0.0.1:5173"}, // Vite en ambos hosts locales
		RoomTTL:           12 * time.Hour,
		HandoffAfter:      5 * time.Minute,
	}
	if !reflect.DeepEqual(c, want) {
		t.Errorf("Load() =\n %+v\nwant\n %+v", c, want)
	}
}

func TestLoadOverrides(t *testing.T) {
	c, err := Load(env(map[string]string{
		"SYNC_CORE_ADDR":        ":9090",
		"REDIS_URL":             "redis://redis:6379/1",
		"JWT_SECRET":            goodSecret,
		"JWT_ISSUER":            "iss",
		"JWT_AUDIENCE":          "aud",
		"JWT_LEGACY_AUDIENCE":   "tint:room",
		"ALLOWED_ORIGINS":       "tint.app, localhost:5173 ,",
		"ROOM_TTL":              "30m",
		"CONTROL_HANDOFF_AFTER": "90s",
	}))
	if err != nil {
		t.Fatal(err)
	}
	if c.Addr != ":9090" || c.RedisURL != "redis://redis:6379/1" || c.JWTIssuer != "iss" || c.JWTAudience != "aud" || c.JWTLegacyAudience != "tint:room" || c.RoomTTL != 30*time.Minute || c.HandoffAfter != 90*time.Second {
		t.Errorf("overrides no aplicados: %+v", c)
	}
	if !reflect.DeepEqual(c.AllowedOrigins, []string{"tint.app", "localhost:5173"}) {
		t.Errorf("AllowedOrigins = %q", c.AllowedOrigins)
	}
}

func TestLoadErrors(t *testing.T) {
	if _, err := Load(env(nil)); !errors.Is(err, ErrMissingSecret) {
		t.Errorf("sin JWT_SECRET: err = %v", err)
	}
	if _, err := Load(env(map[string]string{"JWT_SECRET": goodSecret, "ROOM_TTL": "doce"})); err == nil {
		t.Error("ROOM_TTL inválido debe fallar")
	}
	if _, err := Load(env(map[string]string{"JWT_SECRET": goodSecret, "ROOM_TTL": "-1h"})); err == nil {
		t.Error("ROOM_TTL no positivo debe fallar")
	}
	if _, err := Load(env(map[string]string{"JWT_SECRET": goodSecret, "CONTROL_HANDOFF_AFTER": "0s"})); err == nil {
		t.Error("CONTROL_HANDOFF_AFTER no positivo debe fallar")
	}
}

// Falla rápido: un JWT_SECRET vacío, corto o de ejemplo permitiría falsificar
// tickets, así que el servicio no arranca. El error nunca incluye el valor.
func TestLoadRejectsWeakSecret(t *testing.T) {
	tests := []struct {
		name, secret string
		want         error
	}{
		{"vacío", "", ErrMissingSecret},
		{"solo espacios", "   \t ", ErrMissingSecret},
		{"31 bytes", strings.Repeat("a", 31), ErrWeakSecret},
		{"31 bytes con espacios alrededor", "  " + strings.Repeat("a", 31) + "  ", ErrWeakSecret},
		{"change-in-prod", "dev-secret-CHANGE-IN-PROD-xxxxxxxxxxxxxxxx", ErrWeakSecret},
		{"change-me", "please-change-me-xxxxxxxxxxxxxxxxxxxxxx", ErrWeakSecret},
		{"changeme", "ChangeMexxxxxxxxxxxxxxxxxxxxxxxxxxx", ErrWeakSecret},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			_, err := Load(env(map[string]string{"JWT_SECRET": tt.secret}))
			if !errors.Is(err, tt.want) {
				t.Fatalf("err = %v, want %v", err, tt.want)
			}
			if strings.TrimSpace(tt.secret) != "" && strings.Contains(err.Error(), strings.TrimSpace(tt.secret)) {
				t.Errorf("el error expone el secreto: %v", err)
			}
		})
	}
}

// JWT_AUDIENCE definida pero vacía es un error de despliegue, no "usa el valor
// por defecto": se rechaza para no aceptar una audiencia que nadie eligió.
func TestLoadRejectsEmptyAudience(t *testing.T) {
	for _, raw := range []string{"", "   "} {
		_, err := Load(env(map[string]string{"JWT_SECRET": goodSecret, "JWT_AUDIENCE": raw}))
		if !errors.Is(err, ErrEmptyAudience) {
			t.Errorf("JWT_AUDIENCE=%q: err = %v, want ErrEmptyAudience", raw, err)
		}
	}
}
