package main

import (
	"strings"
	"testing"
	"time"
)

func env(values map[string]string) func(string) string {
	return func(key string) string { return values[key] }
}

func validEnv() map[string]string {
	return map[string]string{
		"CONSUL_HTTP_TOKEN":  "registrar-token-aaaa",
		"REGISTRAR_SERVICES": "identity-api:8081/api/v1/healthz sync-core:8080/healthz",
	}
}

func TestLoadConfigDefaults(t *testing.T) {
	cfg, err := LoadConfig(env(validEnv()))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.ConsulAddr != "http://consul:8500" || cfg.Token != "registrar-token-aaaa" {
		t.Fatalf("consul = %q token = %q", cfg.ConsulAddr, cfg.Token)
	}
	if cfg.Interval != time.Second || cfg.CheckInterval != time.Second || cfg.CheckTimeout != time.Second {
		t.Fatalf("intervalos = %v %v %v", cfg.Interval, cfg.CheckInterval, cfg.CheckTimeout)
	}
	if cfg.CheckFailures != 2 || cfg.DeregisterAfter != time.Minute || cfg.Port != 8090 || cfg.LogLevel != "info" {
		t.Fatalf("cfg = %+v", cfg)
	}
	want := []ServiceSpec{{"identity-api", 8081, "/api/v1/healthz"}, {"sync-core", 8080, "/healthz"}}
	if len(cfg.Services) != 2 || cfg.Services[0] != want[0] || cfg.Services[1] != want[1] {
		t.Fatalf("services = %+v", cfg.Services)
	}
}

func TestLoadConfigOverrides(t *testing.T) {
	values := validEnv()
	values["CONSUL_HTTP_ADDR"] = "https://registry:8501/"
	values["REGISTRAR_INTERVAL"] = "500ms"
	values["REGISTRAR_CHECK_INTERVAL"] = "2s"
	values["REGISTRAR_CHECK_TIMEOUT"] = "1500ms"
	values["REGISTRAR_CHECK_FAILURES"] = "3"
	values["REGISTRAR_DEREGISTER_AFTER"] = "5m"
	values["REGISTRAR_PORT"] = "9000"
	values["LOG_LEVEL"] = "DEBUG"

	cfg, err := LoadConfig(env(values))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.ConsulAddr != "https://registry:8501" || cfg.Interval != 500*time.Millisecond ||
		cfg.CheckInterval != 2*time.Second || cfg.CheckTimeout != 1500*time.Millisecond ||
		cfg.CheckFailures != 3 || cfg.DeregisterAfter != 5*time.Minute || cfg.Port != 9000 || cfg.LogLevel != "debug" {
		t.Fatalf("cfg = %+v", cfg)
	}
}

func TestLoadConfigRejectsInvalidValues(t *testing.T) {
	cases := map[string]map[string]string{
		"sin token":                     {"CONSUL_HTTP_TOKEN": ""},
		"sin servicios":                 {"REGISTRAR_SERVICES": " "},
		"consul sin esquema":            {"CONSUL_HTTP_ADDR": "consul:8500"},
		"intervalo inválido":            {"REGISTRAR_INTERVAL": "rápido"},
		"intervalo muy corto":           {"REGISTRAR_INTERVAL": "10ms"},
		"chequeo bajo el mínimo":        {"REGISTRAR_CHECK_INTERVAL": "500ms"},
		"timeout no positivo":           {"REGISTRAR_CHECK_TIMEOUT": "0s"},
		"fallos no numéricos":           {"REGISTRAR_CHECK_FAILURES": "dos"},
		"fallos en cero":                {"REGISTRAR_CHECK_FAILURES": "0"},
		"baja bajo el mínimo de Consul": {"REGISTRAR_DEREGISTER_AFTER": "30s"},
		"puerto inválido":               {"REGISTRAR_PORT": "70000"},
		"nivel de log inválido":         {"LOG_LEVEL": "verbose"},
	}
	for name, overrides := range cases {
		t.Run(name, func(t *testing.T) {
			values := validEnv()
			for key, value := range overrides {
				values[key] = value
			}
			if _, err := LoadConfig(env(values)); err == nil {
				t.Fatalf("debía fallar con %v", overrides)
			}
		})
	}
}

func TestParseServices(t *testing.T) {
	specs, err := ParseServices("identity-api:8081/api/v1/healthz,\n  web:5173  analytics:8084/healthz")
	if err != nil {
		t.Fatal(err)
	}
	got := make([]string, len(specs))
	for i, s := range specs {
		got[i] = s.String()
	}
	if strings.Join(got, " ") != "identity-api:8081/api/v1/healthz web:5173/healthz analytics:8084/healthz" {
		t.Fatalf("specs = %v", got)
	}
}

func TestParseServicesRejectsBadSpecs(t *testing.T) {
	for _, raw := range []string{
		"identity-api",                  // sin puerto
		"identity-api:/healthz",         // puerto vacío
		"identity-api:0/healthz",        // puerto fuera de rango
		"identity-api:abc",              // puerto no numérico
		"Identity_API:8081",             // nombre que no es una etiqueta DNS
		"web:5173 web:5174",             // repetido
		"web:5173healthz",               // ruta sin barra
		"-web:5173",                     // empieza por guion
		"web:5173/health z",             // espacio dentro (dos specs, la segunda inválida)
		strings.Repeat("a", 64) + ":80", // etiqueta de más de 63 caracteres
	} {
		if specs, err := ParseServices(raw); err == nil {
			t.Fatalf("%q debía fallar, dio %+v", raw, specs)
		}
	}
}
