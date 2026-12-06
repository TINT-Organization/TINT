package ws

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/coder/websocket"
	"github.com/golang-jwt/jwt/v5"

	"github.com/HanamDavid/tint-monorepo/services/sync-core/internal/syncevent"
)

// syncBuffer es un io.Writer seguro para el logger que comparten los handlers.
type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func (b *syncBuffer) lines(t *testing.T) []map[string]any {
	t.Helper()
	var out []map[string]any
	for _, l := range strings.Split(strings.TrimSpace(b.String()), "\n") {
		if l == "" {
			continue
		}
		var m map[string]any
		if err := json.Unmarshal([]byte(l), &m); err != nil {
			t.Fatalf("log no JSON %q: %v", l, err)
		}
		out = append(out, m)
	}
	return out
}

// captureLogs redirige el logger por defecto mientras dure la prueba.
func captureLogs(t *testing.T) *syncBuffer {
	t.Helper()
	buf := &syncBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(buf, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return buf
}

// AC1 de ADR 0030: un ticket de otro servicio que además está caducado se
// rechaza con 401 antes del upgrade (nunca llega al 4003 de "expirado").
func TestForeignAudienceExpiredRejectedBeforeUpgrade(t *testing.T) {
	s := newServer(t, time.Second)
	tok, err := jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.MapClaims{
		"sub": "u-x", "room_id": room, "role": "host", "jti": "j-foreign",
		"iss": "tint-identity", "aud": "tint:voice", "exp": time.Now().Add(-time.Minute).Unix(),
	}).SignedString([]byte(secret))
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	c, resp, err := websocket.Dial(ctx, s.wsURL(room, tok), nil)
	if err == nil {
		c.CloseNow()
		t.Fatal("un ticket ajeno y caducado no debe hacer upgrade")
	}
	if resp == nil || resp.StatusCode != http.StatusUnauthorized {
		t.Errorf("status = %v, want 401", resp)
	}
}

// Cada rechazo del handshake deja una línea warn con el motivo, el status y
// la sala, nunca el token.
func TestHandshakeRejectionsAreLogged(t *testing.T) {
	logs := captureLogs(t)
	s := newServer(t, time.Second)
	_ = s.mr.Set(syncevent.RevokedKey("j-old"), "1")
	tests := []struct {
		name, token, reason string
		status              float64
	}{
		{"audiencia ajena", tokenAud(t, "host", room, "tint:voice"), "audience", 401},
		{"basura", "basura", "malformed", 401},
		{"otra sala", token(t, "host", "otra"), "room_mismatch", 403},
		{"expirado", expiredToken(t, room), "expired", 4003},
		{"revocado", tokenWithJTI(t, "j-old"), "revoked", 4001},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			if c, _, err := websocket.Dial(ctx, s.wsURL(room, tt.token), nil); err == nil {
				_, _, _ = c.Read(ctx)
				c.CloseNow()
			}
			var found map[string]any
			for _, l := range logs.lines(t) {
				if l["msg"] == "ws: token rechazado" && l["reason"] == tt.reason {
					found = l
				}
			}
			if found == nil {
				t.Fatalf("sin log de rechazo con reason=%q: %s", tt.reason, logs)
			}
			if found["level"] != "WARN" || found["room_id"] != room || found["status"] != tt.status {
				t.Errorf("log = %v, want level WARN, room_id %q, status %v", found, room, tt.status)
			}
			if strings.Contains(logs.String(), tt.token) {
				t.Error("el log expone el token")
			}
		})
	}
}
