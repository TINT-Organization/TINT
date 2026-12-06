package server

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/HanamDavid/tint-monorepo/services/social-core/internal/auth"
)

// lookupEnv simula os.LookupEnv: una clave presente con valor vacío cuenta
// como definida.
func lookupEnv(m map[string]string) func(string) (string, bool) {
	return func(k string) (string, bool) { v, ok := m[k]; return v, ok }
}

// Falla rápido: con un JWT_SECRET vacío, corto o de ejemplo cualquiera podría
// firmar tickets, y una JWT_AUDIENCE definida pero vacía es un error de
// despliegue. El servicio se niega a arrancar y el error nunca lleva el valor.
func TestRunFailsFastOnInsecureConfig(t *testing.T) {
	tests := []struct {
		name string
		env  map[string]string
		want error
	}{
		{"sin JWT_SECRET", map[string]string{}, ErrMissingSecret},
		{"JWT_SECRET vacío", map[string]string{"JWT_SECRET": ""}, ErrMissingSecret},
		{"JWT_SECRET solo espacios", map[string]string{"JWT_SECRET": "  \t "}, ErrMissingSecret},
		{"JWT_SECRET de 31 bytes", map[string]string{"JWT_SECRET": strings.Repeat("a", 31)}, auth.ErrWeakSecret},
		{"31 bytes con espacios alrededor", map[string]string{"JWT_SECRET": "  " + strings.Repeat("a", 31) + "  "}, auth.ErrWeakSecret},
		{"change-in-prod", map[string]string{"JWT_SECRET": "dev-secret-CHANGE-IN-PROD-0123456789abcdef"}, auth.ErrWeakSecret},
		{"change-me", map[string]string{"JWT_SECRET": "please-change-me-0123456789abcdefghijkl"}, auth.ErrWeakSecret},
		{"changeme", map[string]string{"JWT_SECRET": "ChangeMe0123456789abcdefghijklmnopq"}, auth.ErrWeakSecret},
		{"JWT_AUDIENCE vacía", map[string]string{"JWT_SECRET": testSecret, "JWT_AUDIENCE": ""}, ErrEmptyAudience},
		{"JWT_AUDIENCE solo espacios", map[string]string{"JWT_SECRET": testSecret, "JWT_AUDIENCE": "  "}, ErrEmptyAudience},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			tt.env["SOCIAL_CORE_ADDR"] = "127.0.0.1:0"
			done := make(chan error, 1)
			go func() { done <- Run(lookupEnv(tt.env)) }()
			select {
			case err := <-done:
				if !errors.Is(err, tt.want) {
					t.Fatalf("Run() = %v, want %v", err, tt.want)
				}
				if sec := strings.TrimSpace(tt.env["JWT_SECRET"]); sec != "" && strings.Contains(err.Error(), sec) {
					t.Errorf("el error expone el secreto: %v", err)
				}
			case <-time.After(2 * time.Second):
				t.Fatal("Run() arrancó con una configuración insegura")
			}
		})
	}
}

// Sin JWT_AUDIENCE, la audiencia es la propia de social-core (ADR 0030),
// nunca tint:room.
func TestDefaultAudienceIsOwn(t *testing.T) {
	if d := DefaultDeps(func(string) string { return "" }); d.JWTAudience != "tint:social" {
		t.Fatalf("JWTAudience = %q, want tint:social", d.JWTAudience)
	}
}

func TestHealthz(t *testing.T) {
	rec := httptest.NewRecorder()
	NewRouter().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var body map[string]string
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("invalid JSON: %v", err)
	}
	if body["status"] != "ok" || body["service"] != "social-core" {
		t.Errorf("unexpected body: %v", body)
	}
}

func TestHealthzRejectsPost(t *testing.T) {
	rec := httptest.NewRecorder()
	NewRouter().ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/healthz", nil))

	if rec.Code != http.StatusMethodNotAllowed {
		t.Fatalf("status = %d, want 405", rec.Code)
	}
}

func TestCorrelationIDIsReturnedOnHTTPError(t *testing.T) {
	req := httptest.NewRequest(http.MethodGet, "/ws/social", nil)
	req.Header.Set("X-Correlation-ID", "trace-123")
	rec := httptest.NewRecorder()
	NewRouterWithDeps(testDeps(testSecret)).ServeHTTP(rec, req)

	if rec.Code != http.StatusBadRequest {
		t.Fatalf("status = %d, want 400", rec.Code)
	}
	if got := rec.Header().Get("X-Correlation-ID"); got != "trace-123" {
		t.Fatalf("correlation ID = %q, want trace-123", got)
	}
	var body map[string]string
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("invalid JSON: %v", err)
	}
	if body["correlation_id"] != "trace-123" {
		t.Fatalf("error correlation ID = %q, want trace-123", body["correlation_id"])
	}
}

func TestInternalEventStartAndStop(t *testing.T) {
	router := NewRouterWithDeps(testDeps(testSecret))

	rec := httptest.NewRecorder()
	router.ServeHTTP(
		rec,
		httptest.NewRequest(http.MethodPost, "/internal/events/start/room-1", strings.NewReader(`{"hostId":"host-1"}`)),
	)
	if rec.Code != http.StatusOK {
		t.Fatalf("start status = %d, body = %s", rec.Code, rec.Body.String())
	}
	var body map[string]string
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	if body["roomId"] != "room-1" || body["sessionId"] != "social-room-1" {
		t.Fatalf("unexpected start body: %v", body)
	}

	rec = httptest.NewRecorder()
	router.ServeHTTP(rec, httptest.NewRequest(http.MethodDelete, "/internal/events/start/room-1", nil))
	if rec.Code != http.StatusNoContent {
		t.Fatalf("stop status = %d, body = %s", rec.Code, rec.Body.String())
	}
}

func TestAddr(t *testing.T) {
	empty := func(string) string { return "" }
	if got := Addr(empty); got != defaultAddr {
		t.Errorf("Addr() = %q, want %q", got, defaultAddr)
	}
	custom := func(string) string { return ":9999" }
	if got := Addr(custom); got != ":9999" {
		t.Errorf("Addr() = %q, want :9999", got)
	}
}

func TestRunFailsOnInvalidAddr(t *testing.T) {
	invalid := lookupEnv(map[string]string{"JWT_SECRET": testSecret, "SOCIAL_CORE_ADDR": "invalid-addr"})
	if err := Run(invalid); err == nil {
		t.Fatal("Run() with invalid addr should fail")
	}
}
