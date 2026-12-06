package auth

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"
)

// testSecret tiene 32 bytes y ningún marcador de secreto de ejemplo.
const testSecret = "k8Vq2pLm9Xw4Rt7Yz1Bn6Hc3Jd5Fg0Sa"

func signGuest(payload map[string]any, secret string) string {
	header := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"HS256","typ":"JWT"}`))
	raw, _ := json.Marshal(payload)
	body := base64.RawURLEncoding.EncodeToString(raw)
	mac := hmac.New(sha256.New, []byte(secret))
	_, _ = mac.Write([]byte(header + "." + body))
	return header + "." + body + "." + base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
}

var guestCfg = GuestConfig{Secret: testSecret, Issuer: "tint-identity", Audience: "tint:social"}

func guestClaims(now time.Time, mutate func(map[string]any)) map[string]any {
	c := map[string]any{
		"sub": "guest:1", "room_id": "r1", "role": "participant", "nick": "Invitado",
		"jti": "jti-1", "iss": "tint-identity", "aud": "tint:social",
		"iat": now.Unix(), "exp": now.Add(time.Hour).Unix(),
	}
	if mutate != nil {
		mutate(c)
	}
	return c
}

func TestVerifyGuestOKAndWrongRoom(t *testing.T) {
	now := time.Now()
	token := signGuest(guestClaims(now, nil), testSecret)
	got, err := VerifyGuest(token, guestCfg, "r1", now)
	if err != nil {
		t.Fatalf("VerifyGuest = %v", err)
	}
	if got.Subject != "guest:1" || !got.IsGuest || got.Nick != "Invitado" || got.JTI != "jti-1" {
		t.Fatalf("claims = %+v", got)
	}
	if _, err := VerifyGuest(token, guestCfg, "otra", now); !errors.Is(err, ErrWrongRoom) {
		t.Fatalf("sala distinta debe dar ErrWrongRoom, got %v", err)
	}
	bad := guestCfg
	bad.Secret = "otra"
	if _, err := VerifyGuest(token, bad, "r1", now); !errors.Is(err, ErrInvalidToken) {
		t.Fatalf("firma mala debe dar ErrInvalidToken, got %v", err)
	}
	expired := signGuest(guestClaims(now, func(c map[string]any) { c["exp"] = now.Add(-time.Hour).Unix() }), testSecret)
	if _, err := VerifyGuest(expired, guestCfg, "r1", now); !errors.Is(err, ErrExpired) {
		t.Fatalf("expirado debe dar ErrExpired, got %v", err)
	}
	// Caducado y de otra sala: ErrWrongRoom (403 sin upgrade, ADR 0014).
	if _, err := VerifyGuest(expired, guestCfg, "otra", now); !errors.Is(err, ErrWrongRoom) {
		t.Fatalf("expirado de otra sala debe dar ErrWrongRoom, got %v", err)
	}
	// aud como arreglo de un elemento (RFC 7519) equivale al texto.
	arr := signGuest(guestClaims(now, func(c map[string]any) { c["aud"] = []string{"tint:social"} }), testSecret)
	if _, err := VerifyGuest(arr, guestCfg, "r1", now); err != nil {
		t.Fatalf("aud arreglo de uno = %v", err)
	}
}

// Sin jti el token no se puede revocar; sin iss/aud/exp no es de identity-api.
func TestVerifyGuestRequiresRegisteredClaims(t *testing.T) {
	now := time.Now()
	cases := map[string]func(map[string]any){
		"sin jti":        func(c map[string]any) { delete(c, "jti") },
		"sin exp":        func(c map[string]any) { delete(c, "exp") },
		"iss ajeno":      func(c map[string]any) { c["iss"] = "otro" },
		"sin iss":        func(c map[string]any) { delete(c, "iss") },
		"aud ajena":      func(c map[string]any) { c["aud"] = "otra" },
		"aud arreglo":    func(c map[string]any) { c["aud"] = []string{"otra"} },
		"aud no texto":   func(c map[string]any) { c["aud"] = 3 },
		"sin sub":        func(c map[string]any) { c["sub"] = "" },
		"payload basura": func(c map[string]any) { c["exp"] = "mañana" },
	}
	for name, mutate := range cases {
		t.Run(name, func(t *testing.T) {
			if _, err := VerifyGuest(signGuest(guestClaims(now, mutate), testSecret), guestCfg, "r1", now); err == nil {
				t.Fatal("debe fallar")
			}
		})
	}
}

func TestGuestConfigDefaults(t *testing.T) {
	now := time.Now()
	token := signGuest(guestClaims(now, nil), testSecret)
	if _, err := VerifyGuest(token, GuestConfig{Secret: testSecret}, "r1", now); err != nil {
		t.Fatalf("iss/aud por defecto (tint-identity, tint:social) = %v", err)
	}
}

// AC1 de ADR 0030: social-core solo acepta tickets HS256 con su propia
// audiencia (JWT_AUDIENCE, tint:social en Compose) y, durante la transición,
// la de JWT_LEGACY_AUDIENCE si tiene valor. Otra audiencia = token inválido.
func TestVerifyGuestAudiencePerService(t *testing.T) {
	const own, legacy = "tint:social", "tint:room"
	now := time.Now()
	tests := []struct {
		name   string
		legacy string
		aud    any
		ok     bool
	}{
		{"propia", "", own, true},
		{"propia en lista de uno", "", []string{own}, true},
		// ADR 0030 descartó los tickets con varias audiencias: identity-api
		// emite siempre un aud de un solo valor, así que una lista con más de
		// uno se rechaza aunque contenga la propia.
		{"propia en lista de varias", "", []string{"tint:otra", own}, false},
		{"propia y legada en lista", legacy, []string{own, legacy}, false},
		{"sync", legacy, "tint:sync", false},
		{"voice", legacy, "tint:voice", false},
		{"stream", legacy, "tint:stream", false},
		{"analytics", legacy, "tint:analytics", false},
		{"api", legacy, "tint:api", false},
		{"lista sin la propia", legacy, []string{"tint:sync", "tint:voice"}, false},
		{"lista vacía", legacy, []string{}, false},
		{"vacía con la variable vacía", "", "", false},
		{"legada con la variable vacía", "", legacy, false},
		{"legada en lista con la variable vacía", "", []string{legacy}, false},
		{"legada con la variable definida", legacy, legacy, true},
		{"legada en lista de uno con la variable definida", legacy, []string{legacy}, true},
		{"legada en lista de varias con la variable definida", legacy, []string{"tint:voice", legacy}, false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			cfg := GuestConfig{Secret: testSecret, Issuer: "tint-identity", Audience: own, LegacyAudience: tt.legacy}
			tok := signGuest(guestClaims(now, func(c map[string]any) { c["aud"] = tt.aud }), testSecret)
			_, err := VerifyGuest(tok, cfg, "r1", now)
			if tt.ok && err != nil {
				t.Fatalf("aud %v debe aceptarse: %v", tt.aud, err)
			}
			if !tt.ok && !errors.Is(err, ErrInvalidToken) {
				t.Fatalf("aud %v: err = %v, want ErrInvalidToken", tt.aud, err)
			}
		})
	}
}

// Un ticket de otro servicio ya vencido es inválido (401), no expirado (4003).
func TestVerifyGuestExpiredForeignAudience(t *testing.T) {
	now := time.Now()
	cfg := GuestConfig{Secret: testSecret, Audience: "tint:social", LegacyAudience: "tint:social"}
	tok := signGuest(guestClaims(now, func(c map[string]any) {
		c["aud"] = "tint:voice"
		c["exp"] = now.Add(-time.Minute).Unix()
	}), testSecret)
	if _, err := VerifyGuest(tok, cfg, "r1", now); !errors.Is(err, ErrInvalidToken) {
		t.Fatalf("err = %v, want ErrInvalidToken", err)
	}
}

func TestVerifyGuestRejectsEmptySecret(t *testing.T) {
	now := time.Now()
	token := signGuest(guestClaims(now, nil), "")
	if _, err := VerifyGuest(token, GuestConfig{}, "r1", now); !errors.Is(err, ErrInvalidToken) {
		t.Fatalf("secreto vacío debe fallar cerrado, got %v", err)
	}
}

func TestBearerToken(t *testing.T) {
	got, err := BearerToken("Bearer abc", "")
	if err != nil || got != "abc" {
		t.Fatalf("header = %q, %v", got, err)
	}
	got, err = BearerToken("", "q123")
	if err != nil || got != "q123" {
		t.Fatalf("query = %q, %v", got, err)
	}
	if _, err := BearerToken("", ""); err != ErrMissingToken {
		t.Fatalf("sin token debe dar ErrMissingToken, got %v", err)
	}
}

// Solo HS256: un token con otro alg en el header (RS256 de Firebase, none,
// HS512...) se rechaza aunque el HMAC-SHA256 del contenido sea correcto.
func TestVerifyGuestRequiresHS256Header(t *testing.T) {
	now := time.Now()
	raw, _ := json.Marshal(guestClaims(now, nil))
	body := base64.RawURLEncoding.EncodeToString(raw)
	for name, h := range map[string]string{
		"RS256":         `{"alg":"RS256","kid":"k1","typ":"JWT"}`,
		"none":          `{"alg":"none","typ":"JWT"}`,
		"HS512":         `{"alg":"HS512","typ":"JWT"}`,
		"sin alg":       `{"typ":"JWT"}`,
		"header basura": `{alg`,
	} {
		t.Run(name, func(t *testing.T) {
			header := base64.RawURLEncoding.EncodeToString([]byte(h))
			mac := hmac.New(sha256.New, []byte(testSecret))
			_, _ = mac.Write([]byte(header + "." + body))
			tok := header + "." + body + "." + base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
			if _, err := VerifyGuest(tok, guestCfg, "r1", now); !errors.Is(err, ErrInvalidToken) {
				t.Fatalf("err = %v, want ErrInvalidToken", err)
			}
		})
	}
}

// CheckSecret: un secreto vacío, corto o de ejemplo permitiría falsificar
// tickets. Se mide recortado y el error nunca lleva el valor.
func TestCheckSecret(t *testing.T) {
	tests := []struct {
		name, secret string
		want         error
	}{
		{"válido", testSecret, nil},
		{"vacío", "", ErrMissingSecret},
		{"espacios", " \t ", ErrMissingSecret},
		{"31 bytes", strings.Repeat("a", 31), ErrWeakSecret},
		{"31 bytes con espacios", "  " + strings.Repeat("a", 31) + "  ", ErrWeakSecret},
		{"change-in-prod", "dev-secret-CHANGE-IN-PROD-0123456789abcdef", ErrWeakSecret},
		{"change-me", "please-change-me-0123456789abcdefghijkl", ErrWeakSecret},
		{"changeme", "ChangeMe0123456789abcdefghijklmnopq", ErrWeakSecret},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			err := CheckSecret(tt.secret)
			if !errors.Is(err, tt.want) {
				t.Fatalf("CheckSecret = %v, want %v", err, tt.want)
			}
			if err != nil && strings.TrimSpace(tt.secret) != "" && strings.Contains(err.Error(), strings.TrimSpace(tt.secret)) {
				t.Errorf("el error expone el secreto: %v", err)
			}
		})
	}
}

// VerifyGuest falla cerrado con un secreto inseguro aunque la firma cuadre.
func TestVerifyGuestRejectsWeakSecret(t *testing.T) {
	now := time.Now()
	weak := "dev-secret-change-in-prod"
	tok := signGuest(guestClaims(now, nil), weak)
	if _, err := VerifyGuest(tok, GuestConfig{Secret: weak, Audience: "tint:social"}, "r1", now); !errors.Is(err, ErrInvalidToken) {
		t.Fatalf("err = %v, want ErrInvalidToken", err)
	}
}

// Solo los roles que emite identity-api: host, cohost y participant. Un rol
// desconocido (o vacío) es un token inválido, nunca un participante.
func TestVerifyGuestRole(t *testing.T) {
	now := time.Now()
	for role, ok := range map[string]bool{
		"host": true, "cohost": true, "participant": true,
		"admin": false, "HOST": false, "": false, "moderator": false,
	} {
		t.Run(role, func(t *testing.T) {
			tok := signGuest(guestClaims(now, func(c map[string]any) { c["role"] = role }), testSecret)
			got, err := VerifyGuest(tok, guestCfg, "r1", now)
			if ok && (err != nil || got.Role != role) {
				t.Fatalf("role %q: %+v, %v", role, got, err)
			}
			if !ok && !errors.Is(err, ErrInvalidToken) {
				t.Fatalf("role %q: err = %v, want ErrInvalidToken", role, err)
			}
		})
	}
	// Sin claim role también es inválido.
	tok := signGuest(guestClaims(now, func(c map[string]any) { delete(c, "role") }), testSecret)
	if _, err := VerifyGuest(tok, guestCfg, "r1", now); !errors.Is(err, ErrInvalidToken) {
		t.Fatalf("sin role: err = %v, want ErrInvalidToken", err)
	}
}

// Reason clasifica el rechazo para el log sin exponer el token.
func TestReason(t *testing.T) {
	now := time.Now()
	tok := func(mutate func(map[string]any)) string { return signGuest(guestClaims(now, mutate), testSecret) }
	rs256 := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"RS256"}`)) + "." + strings.SplitN(tok(nil), ".", 2)[1]
	tests := []struct {
		name, token, room, want string
		cfg                     GuestConfig
	}{
		{"malformado", "basura", "r1", "malformed", guestCfg},
		{"alg distinto", rs256, "r1", "algorithm", guestCfg},
		{"firma", signGuest(guestClaims(now, nil), "otro-secreto-0123456789abcdefghij"), "r1", "signature", guestCfg},
		{"secreto inseguro", tok(nil), "r1", "insecure_secret", GuestConfig{Secret: "corto"}},
		{"audiencia ajena", tok(func(c map[string]any) { c["aud"] = "tint:voice" }), "r1", "audience", guestCfg},
		{"audiencia ajena y caducado", tok(func(c map[string]any) {
			c["aud"] = "tint:voice"
			c["exp"] = now.Add(-time.Minute).Unix()
		}), "r1", "audience", guestCfg},
		{"varias audiencias", tok(func(c map[string]any) { c["aud"] = []string{"tint:social", "tint:sync"} }), "r1", "audience", guestCfg},
		{"emisor", tok(func(c map[string]any) { c["iss"] = "otro" }), "r1", "issuer", guestCfg},
		{"sin jti", tok(func(c map[string]any) { delete(c, "jti") }), "r1", "missing_claim", guestCfg},
		{"sin exp", tok(func(c map[string]any) { delete(c, "exp") }), "r1", "missing_claim", guestCfg},
		{"rol", tok(func(c map[string]any) { c["role"] = "admin" }), "r1", "unknown_role", guestCfg},
		{"otra sala", tok(nil), "r2", "room_mismatch", guestCfg},
		{"caducado", tok(func(c map[string]any) { c["exp"] = now.Add(-time.Minute).Unix() }), "r1", "expired", guestCfg},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			_, err := VerifyGuest(tt.token, tt.cfg, tt.room, now)
			if !errors.Is(err, ErrInvalidToken) && !errors.Is(err, ErrWrongRoom) && !errors.Is(err, ErrExpired) {
				t.Fatalf("err = %v, want un error de token", err)
			}
			if got := Reason(err); got != tt.want {
				t.Errorf("Reason(%v) = %q, want %q", err, got, tt.want)
			}
		})
	}
	if got := Reason(nil); got != "" {
		t.Errorf("Reason(nil) = %q, want vacío", got)
	}
	if got := Reason(ErrMissingToken); got != "missing" {
		t.Errorf("Reason(ErrMissingToken) = %q, want missing", got)
	}
	if got := Reason(errors.New("otro")); got != "invalid" {
		t.Errorf("Reason(desconocido) = %q, want invalid", got)
	}
}
