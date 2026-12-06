package server

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	"nhooyr.io/websocket"

	"github.com/alicebob/miniredis/v2"

	"github.com/HanamDavid/tint-monorepo/services/social-core/internal/chat"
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

// findReject busca la línea warn de rechazo con ese motivo y esa ruta.
func findReject(t *testing.T, logs *syncBuffer, reason, route string) map[string]any {
	t.Helper()
	for _, l := range logs.lines(t) {
		if l["msg"] == "social: token rechazado" && l["reason"] == reason && l["route"] == route {
			return l
		}
	}
	t.Fatalf("sin log de rechazo reason=%q route=%q: %s", reason, route, logs)
	return nil
}

// Cada token rechazado en /ws/social y en GET …/chat deja una línea warn con
// el motivo, la ruta, el status y la sala, nunca el token.
func TestTokenRejectionsAreLogged(t *testing.T) {
	logs := captureLogs(t)
	mr := miniredis.RunT(t)
	base, _ := closedReplica(t, mr, testSecret)
	if err := mr.Set(chat.RevokedKey("jti-revocado"), "1"); err != nil {
		t.Fatal(err)
	}
	future, past := time.Now().Add(time.Hour), time.Now().Add(-time.Minute)
	foreign := audTicket(t, testSecret, "host", "tint:voice", future)
	revoked := guestToken(t, testSecret, "revocado", "r1", future)

	const ws, rest = "/ws/social", "/api/v1/social/rooms/r1/chat"
	wsCases := []struct {
		name, token, reason string
		status              float64
	}{
		{"audiencia ajena", foreign, "audience", 401},
		{"basura", "basura", "malformed", 401},
		{"otra sala", guestToken(t, testSecret, "guest:x", "otra", future), "room_mismatch", 403},
		{"caducado", guestToken(t, testSecret, "guest:y", "r1", past), "expired", 4003},
		{"revocado", revoked, "revoked", 4001},
	}
	for _, tt := range wsCases {
		t.Run("ws "+tt.name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			c, _, err := websocket.Dial(ctx, wsSocialURL(base, "r1"), &websocket.DialOptions{
				HTTPHeader: map[string][]string{"Authorization": {"Bearer " + tt.token}},
			})
			if err == nil {
				_, _, _ = c.Read(ctx)
				c.Close(websocket.StatusNormalClosure, "")
			}
			l := findReject(t, logs, tt.reason, ws)
			if l["level"] != "WARN" || l["room_id"] != "r1" || l["status"] != tt.status {
				t.Errorf("log = %v, want WARN, room_id r1, status %v", l, tt.status)
			}
		})
	}

	restCases := []struct {
		name, token, reason string
		status              float64
	}{
		{"sin token", "", "missing", 401},
		{"audiencia ajena", foreign, "audience", 401},
		{"participante", guestToken(t, testSecret, "guest:z", "r1", future), "not_moderator", 403},
		{"otra sala", roleTicket(t, testSecret, "host-2", "Bea", "host", "otra"), "room_mismatch", 403},
	}
	for _, tt := range restCases {
		t.Run("rest "+tt.name, func(t *testing.T) {
			getChat(t, base, "r1", tt.token)
			l := findReject(t, logs, tt.reason, rest)
			if l["level"] != "WARN" || l["room_id"] != "r1" || l["status"] != tt.status {
				t.Errorf("log = %v, want WARN, room_id r1, status %v", l, tt.status)
			}
		})
	}

	out := logs.String()
	for _, tok := range []string{foreign, revoked} {
		if strings.Contains(out, tok) || strings.Contains(out, strings.Split(tok, ".")[2]) {
			t.Error("el log expone el token")
		}
	}
}
