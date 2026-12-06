// Package auth valida los tickets de /ws/social y GET /api/v1/social/...
//
// Solo acepta tickets HS256 firmados por identity-api con el JWT_SECRET
// compartido y la audiencia propia (tint:social, ADR 0030), tanto del host
// como del invitado. Los ID tokens de Firebase (RS256) los verifica solo
// identity-api: aquí cualquier alg distinto de HS256 es un token inválido.
// Ante cualquier duda, se rechaza.
package auth

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"
)

// Claims mínimos necesarios para el chat.
type Claims struct {
	Subject string
	RoomID  string
	Role    string
	Nick    string
	// IsGuest: los claims vienen de un ticket HS256 de identity-api ya
	// verificado (host o invitado); isModerator lo exige.
	IsGuest bool
	// JTI identifica el token HS256: permite revocarlo (token:revoked:{jti}).
	JTI string
}

var (
	ErrMissingToken = errors.New("falta token")
	ErrInvalidToken = errors.New("token inválido")
	ErrExpired      = errors.New("token expirado")
	ErrWrongRoom    = errors.New("token no pertenece a esta sala")
	// ErrMissingSecret indica que JWT_SECRET está vacío (o solo tiene espacios).
	ErrMissingSecret = errors.New("JWT_SECRET es obligatorio")
	// ErrWeakSecret indica un JWT_SECRET demasiado corto o de ejemplo: con él
	// cualquiera podría firmar tickets válidos. Nunca lleva el valor.
	ErrWeakSecret = fmt.Errorf("JWT_SECRET inseguro: debe tener al menos %d bytes y no ser un valor de ejemplo", MinSecretBytes)
)

// MinSecretBytes es el tamaño mínimo de JWT_SECRET: 256 bits, la salida de
// HMAC-SHA256.
const MinSecretBytes = 32

// exampleSecretMarkers delatan secretos de ejemplo copiados de .env.example.
var exampleSecretMarkers = []string{"change-in-prod", "change-me", "changeme"}

// CheckSecret rechaza un secreto vacío, de menos de MinSecretBytes o de
// ejemplo (change-in-prod, change-me, changeme, sin distinguir mayúsculas).
// Se mide recortado, pero el valor se usa tal cual para firmar, igual que en
// identity-api.
func CheckSecret(secret string) error {
	secret = strings.TrimSpace(secret)
	if secret == "" {
		return ErrMissingSecret
	}
	if len(secret) < MinSecretBytes {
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

// Valores por defecto del contrato JWT con identity-api (JWT_ISSUER/JWT_AUDIENCE).
const (
	DefaultIssuer   = "tint-identity"
	DefaultAudience = "tint:social" // audiencia propia (ADR 0030), nunca tint:room
)

// GuestConfig es el contrato compartido con identity-api para tokens HS256.
type GuestConfig struct {
	Secret   string
	Issuer   string // vacío = DefaultIssuer
	Audience string // vacío = DefaultAudience
	// LegacyAudience se acepta además de Audience durante la transición de
	// ADR 0030 (JWT_LEGACY_AUDIENCE). Vacía = desactivada (falla cerrado).
	LegacyAudience string
}

type guestPayload struct {
	Sub    string          `json:"sub"`
	RoomID string          `json:"room_id"`
	Role   string          `json:"role"`
	Nick   string          `json:"nick"`
	JTI    string          `json:"jti"`
	Iss    string          `json:"iss"`
	Aud    json.RawMessage `json:"aud"`
	Exp    int64           `json:"exp"`
}

// hasAudience acepta aud como texto o arreglo de un solo texto (RFC 7519
// §4.1.3) si es una de las audiencias aceptadas. ADR 0030 descartó los
// tickets con varias audiencias (uno robado abriría varios servicios) e
// identity-api emite siempre un solo valor: un arreglo de más de un elemento
// se rechaza aunque contenga la propia. Una aceptada vacía nunca vale.
func hasAudience(raw json.RawMessage, accepted ...string) bool {
	var many []string
	var one string
	if json.Unmarshal(raw, &one) == nil {
		many = []string{one}
	} else if json.Unmarshal(raw, &many) != nil {
		return false
	}
	if len(many) != 1 {
		return false
	}
	for _, want := range accepted {
		if want != "" && many[0] == want {
			return true
		}
	}
	return false
}

// validRole indica si el rol es uno de los que emite identity-api.
func validRole(role string) bool {
	switch role {
	case "host", "cohost", "participant":
		return true
	}
	return false
}

// VerifyGuest verifica un ticket HS256 emitido por identity-api (del host o
// del invitado): alg HS256, firma, iss, aud de un solo valor, exp
// obligatorio, sub y jti no vacíos, role host/cohost/participant y que sea de
// wantRoom.
func VerifyGuest(token string, cfg GuestConfig, wantRoom string, now time.Time) (Claims, error) {
	secret := cfg.Secret
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return Claims{}, invalid(errMalformed)
	}
	// Falla cerrado: nunca se verifica con un secreto vacío o de ejemplo.
	if CheckSecret(secret) != nil {
		return Claims{}, invalid(errInsecureSecret)
	}
	if !isHS256Header(parts[0]) {
		return Claims{}, invalid(errAlgorithm)
	}
	mac := hmac.New(sha256.New, []byte(secret))
	_, _ = mac.Write([]byte(parts[0] + "." + parts[1]))
	wantSig := base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
	if !hmac.Equal([]byte(wantSig), []byte(parts[2])) {
		return Claims{}, invalid(errSignature)
	}
	raw, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return Claims{}, invalid(errMalformed)
	}
	var p guestPayload
	if err := json.Unmarshal(raw, &p); err != nil {
		return Claims{}, invalid(errMalformed)
	}
	issuer, audience := cfg.Issuer, cfg.Audience
	if issuer == "" {
		issuer = DefaultIssuer
	}
	if audience == "" {
		audience = DefaultAudience
	}
	// Audiencia propia del servicio o, en la transición, la legada (ADR 0030).
	// Se comprueba antes que exp: un ticket ajeno vencido es inválido (401),
	// nunca "expirado" (4003). Un rol desconocido (o vacío) tampoco es de
	// identity-api: inválido.
	switch {
	case !hasAudience(p.Aud, audience, cfg.LegacyAudience):
		return Claims{}, invalid(errAudience)
	case p.Iss != issuer:
		return Claims{}, invalid(errIssuer)
	case p.Sub == "" || p.JTI == "" || p.Exp == 0:
		return Claims{}, invalid(errMissingClaim)
	case !validRole(p.Role):
		return Claims{}, invalid(errUnknownRole)
	}
	// La sala va antes que exp: ErrExpired solo sale para un token bien
	// firmado y de esta sala, que el handshake cierra con 4003 tras el
	// upgrade (ADR 0014); el de otra sala sigue siendo 403 sin upgrade.
	if wantRoom != "" && p.RoomID != wantRoom {
		return Claims{}, ErrWrongRoom
	}
	if now.Unix() > p.Exp {
		return Claims{}, ErrExpired
	}
	return Claims{Subject: p.Sub, RoomID: p.RoomID, Role: p.Role, Nick: p.Nick, IsGuest: true, JTI: p.JTI}, nil
}

// Causas de ErrInvalidToken, solo para el log (Reason): quien no las
// distingue sigue viendo ErrInvalidToken con errors.Is.
var (
	errMalformed      = errors.New("malformed")
	errInsecureSecret = errors.New("insecure_secret")
	errAlgorithm      = errors.New("algorithm")
	errSignature      = errors.New("signature")
	errAudience       = errors.New("audience")
	errIssuer         = errors.New("issuer")
	errMissingClaim   = errors.New("missing_claim")
	errUnknownRole    = errors.New("unknown_role")
)

func invalid(cause error) error { return fmt.Errorf("%w: %w", ErrInvalidToken, cause) }

// Reason resume por qué se rechazó un token, para registrarlo sin exponer el
// token: missing, malformed, insecure_secret, algorithm, signature, audience,
// issuer, missing_claim, unknown_role, room_mismatch, expired o invalid.
// Devuelve "" si err es nil.
func Reason(err error) string {
	if err == nil {
		return ""
	}
	for _, c := range []error{errMalformed, errInsecureSecret, errAlgorithm, errSignature, errAudience, errIssuer, errMissingClaim, errUnknownRole} {
		if errors.Is(err, c) {
			return c.Error()
		}
	}
	switch {
	case errors.Is(err, ErrMissingToken):
		return "missing"
	case errors.Is(err, ErrWrongRoom):
		return "room_mismatch"
	case errors.Is(err, ErrExpired):
		return "expired"
	}
	return "invalid"
}

// isHS256Header indica si el header JWT declara alg HS256 (y nada más vale).
func isHS256Header(seg string) bool {
	raw, err := base64.RawURLEncoding.DecodeString(seg)
	if err != nil {
		return false
	}
	var h struct {
		Alg string `json:"alg"`
	}
	return json.Unmarshal(raw, &h) == nil && h.Alg == "HS256"
}

// BearerToken extrae el token de un header Authorization o query ?token=.
func BearerToken(header, query string) (string, error) {
	if strings.HasPrefix(header, "Bearer ") && len(header) > 7 {
		return strings.TrimSpace(header[7:]), nil
	}
	if query != "" {
		return query, nil
	}
	return "", ErrMissingToken
}
