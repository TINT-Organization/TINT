package server

import (
	"context"
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"nhooyr.io/websocket"

	"github.com/alicebob/miniredis/v2"
)

func b64JSON(v any) string {
	raw, _ := json.Marshal(v)
	return base64.RawURLEncoding.EncodeToString(raw)
}

// firebaseIDToken firma con RS256 un token con la forma de un ID token de
// Firebase (iss securetoken, aud = proyecto). La firma es válida para key.
func firebaseIDToken(t *testing.T, key *rsa.PrivateKey, sub, name string) string {
	t.Helper()
	now := time.Now()
	signing := b64JSON(map[string]string{"alg": "RS256", "kid": "k1", "typ": "JWT"}) + "." + b64JSON(map[string]any{
		"sub": sub, "name": name, "aud": "tint-login", "iss": "https://securetoken.google.com/tint-login",
		"iat": now.Add(-time.Minute).Unix(), "exp": now.Add(time.Hour).Unix(),
	})
	sum := sha256.Sum256([]byte(signing))
	sig, err := rsa.SignPKCS1v15(rand.Reader, key, crypto.SHA256, sum[:])
	if err != nil {
		t.Fatal(err)
	}
	return signing + "." + base64.RawURLEncoding.EncodeToString(sig)
}

func dialStatus(t *testing.T, url, token string) int {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	c, resp, err := websocket.Dial(ctx, url, &websocket.DialOptions{
		HTTPHeader: map[string][]string{"Authorization": {"Bearer " + token}},
	})
	if err == nil {
		c.Close(websocket.StatusNormalClosure, "")
		return 101
	}
	if resp == nil {
		t.Fatalf("dial sin respuesta: %v", err)
	}
	resp.Body.Close()
	return resp.StatusCode
}

// ADR 0030: solo identity-api verifica ID tokens de Firebase. social-core
// solo acepta tickets HS256 tint:social; un RS256 (aunque su firma sea
// válida) o cualquier otro alg es un 401, en el WebSocket y en REST.
func TestSocialRejectsFirebaseIDTokens(t *testing.T) {
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	mr := miniredis.RunT(t)
	base, _ := closedReplica(t, mr, testSecret)
	url := wsSocialURL(base, "r1")

	now := time.Now()
	payload := b64JSON(map[string]any{
		"sub": "victima", "name": "Host Falso", "aud": "tint-login",
		"iss": "https://securetoken.google.com/tint-login",
		"iat": now.Unix(), "exp": now.Add(time.Hour).Unix(),
	})
	tokens := map[string]string{
		"RS256 bien firmado": firebaseIDToken(t, key, "uid-1", "Ana"),
		"RS256 falsificado":  b64JSON(map[string]string{"alg": "RS256", "kid": "k1", "typ": "JWT"}) + "." + payload + ".firma-falsa",
		"HS256 sin firma":    b64JSON(map[string]string{"alg": "HS256", "typ": "JWT"}) + "." + payload + ".firma-falsa",
		"alg none":           b64JSON(map[string]string{"alg": "none", "typ": "JWT"}) + "." + payload + ".",
	}
	for name, tok := range tokens {
		t.Run(name, func(t *testing.T) {
			if got := dialStatus(t, url, tok); got != http.StatusUnauthorized {
				t.Errorf("WebSocket: status = %d, want 401", got)
			}
			if status, body := getChat(t, base, "r1", tok); status != http.StatusUnauthorized || errorCode(t, body) != "UNAUTHORIZED" {
				t.Errorf("REST: %d %s, want 401 UNAUTHORIZED", status, body)
			}
		})
	}
}

// El host entra con su ticket HS256 tint:social (role host) y modera.
func TestSocialHostJoinsWithServiceTicket(t *testing.T) {
	deps := testDeps(testSecret)
	srv := httptest.NewServer(NewRouterWithDeps(deps))
	defer srv.Close()
	url := "ws://" + strings.TrimPrefix(srv.URL, "http://") + "/ws/social?room_id=r1"
	c := dial(t, url, roleTicket(t, testSecret, "host-1", "Ana", "host", "r1"))
	defer c.Close(websocket.StatusNormalClosure, "")
	if m := readJSON(t, c); m["type"] != "history" {
		t.Fatalf("host join = %v, want history", m)
	}
	if m := readJSON(t, c); m["type"] != "notice" || m["nick"] != "Ana" {
		t.Fatalf("aviso = %v, want joined de Ana", m)
	}
}
