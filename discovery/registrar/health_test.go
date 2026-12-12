package main

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func healthz(t *testing.T, h *Health) (int, map[string]any) {
	t.Helper()
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec.Header().Get("Content-Type") != "application/json" {
		t.Fatalf("Content-Type = %q", rec.Header().Get("Content-Type"))
	}
	var body map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	if body["service"] != "registrar" {
		t.Fatalf("body = %v", body)
	}
	return rec.Code, body
}

func TestHealthIsDegradedUntilTheFirstPass(t *testing.T) {
	code, body := healthz(t, NewHealth(30*time.Second))
	if code != http.StatusServiceUnavailable || body["status"] != "degraded" {
		t.Fatalf("%d %v", code, body)
	}
}

func TestHealthIsALivenessProbeOfTheLoop(t *testing.T) {
	now := time.Unix(1000, 0)
	h := NewHealth(30 * time.Second)
	h.now = func() time.Time { return now }

	h.Record(3, nil)
	if code, body := healthz(t, h); code != http.StatusOK || body["status"] != "ok" || body["consul"] != "ok" ||
		body["instances"] != float64(3) {
		t.Fatalf("%d %v", code, body)
	}

	// Consul caído: el bucle sigue vivo, así que el registrador está sano (ADR 0021: la sonda no
	// depende de otros servicios), y el cuerpo dice por qué no pudo actualizar el registro.
	now = now.Add(time.Second)
	h.Record(0, errors.New("connection refused"))
	code, body := healthz(t, h)
	if code != http.StatusOK || body["consul"] != "error" || body["error"] != "connection refused" {
		t.Fatalf("%d %v", code, body)
	}
	if body["instances"] != float64(3) {
		t.Fatalf("una pasada fallida no borra el último conteo: %v", body)
	}

	now = now.Add(31 * time.Second) // el bucle dejó de completar pasadas
	if code, body := healthz(t, h); code != http.StatusServiceUnavailable || body["status"] != "degraded" {
		t.Fatalf("%d %v", code, body)
	}

	h.Record(2, nil)
	if code, body := healthz(t, h); code != http.StatusOK || body["consul"] != "ok" || body["error"] != nil {
		t.Fatalf("%d %v", code, body)
	}
}
