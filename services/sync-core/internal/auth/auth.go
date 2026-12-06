// Package auth valida los tokens del handshake de /ws/sync (SYNC-BE-01).
//
// Acepta dos emisores de identity-api firmados con HS256 y JWT_SECRET:
// el guest token (role=participant) y el sync-ticket del Host (role=host).
package auth

import (
	"errors"
	"fmt"
	"slices"
	"time"

	"github.com/golang-jwt/jwt/v5"
)

// Role es el rol del usuario dentro de la sala.
type Role string

const (
	RoleHost        Role = "host"
	RoleCohost      Role = "cohost"
	RoleParticipant Role = "participant"
)

var (
	ErrInvalidToken = errors.New("token inválido")
	ErrRoomMismatch = errors.New("el token no pertenece a esta sala")
	ErrUnknownRole  = errors.New("rol desconocido")
	// ErrTokenExpired: firma, iss y aud válidos pero exp vencido. Envuelve
	// ErrInvalidToken para que quien no lo distinga lo siga rechazando.
	ErrTokenExpired = fmt.Errorf("%w: expirado", ErrInvalidToken)
)

// Claims es la identidad verificada de una conexión.
type Claims struct {
	Sub    string
	RoomID string
	Role   Role
	Nick   string
	JTI    string // id del token: permite revocarlo (identity-api)
}

// CanControl indica si el rol puede emitir PLAY/PAUSE/SEEK.
func (c Claims) CanControl() bool {
	return c.Role == RoleHost || c.Role == RoleCohost
}

type tokenClaims struct {
	jwt.RegisteredClaims
	RoomID string `json:"room_id"`
	Role   Role   `json:"role"`
	Nick   string `json:"nick"`
}

// Verifier valida tokens HS256 de identity-api.
type Verifier struct {
	secret    []byte
	issuer    string
	audiences []string // la propia y, si se configuró, la legada
	now       func() time.Time
}

// NewVerifier crea un Verifier con el secreto compartido.
//
// audience es la audiencia propia de sync-core (JWT_AUDIENCE, `tint:sync` en
// Compose; ADR 0030). legacyAudience es la audiencia legada que se acepta
// durante la transición (JWT_LEGACY_AUDIENCE); vacía la desactiva.
func NewVerifier(secret, issuer, audience, legacyAudience string) *Verifier {
	auds := []string{audience}
	if legacyAudience != "" {
		auds = append(auds, legacyAudience)
	}
	return &Verifier{secret: []byte(secret), issuer: issuer, audiences: auds, now: time.Now}
}

// errAudience: el token no es para este servicio (ADR 0030). Se envuelve como
// ErrInvalidToken, igual que un iss o una firma incorrectos.
var errAudience = errors.New("audiencia no aceptada")

// errMissingSub: el token no identifica a nadie.
var errMissingSub = errors.New("sub vacío")

// Reason resume por qué Verify rechazó un token, para registrarlo sin exponer
// el token: audience, expired, signature, issuer, malformed, missing_claim,
// room_mismatch, unknown_role o invalid. Devuelve "" si err es nil.
func Reason(err error) string {
	switch {
	case err == nil:
		return ""
	case errors.Is(err, errAudience):
		return "audience"
	case errors.Is(err, ErrTokenExpired), errors.Is(err, jwt.ErrTokenExpired):
		return "expired"
	case errors.Is(err, ErrRoomMismatch):
		return "room_mismatch"
	case errors.Is(err, ErrUnknownRole):
		return "unknown_role"
	case errors.Is(err, jwt.ErrTokenSignatureInvalid), errors.Is(err, jwt.ErrTokenUnverifiable):
		return "signature"
	case errors.Is(err, jwt.ErrTokenInvalidIssuer):
		return "issuer"
	case errors.Is(err, jwt.ErrTokenRequiredClaimMissing), errors.Is(err, errMissingSub):
		return "missing_claim"
	case errors.Is(err, jwt.ErrTokenMalformed):
		return "malformed"
	default:
		return "invalid"
	}
}

// acceptsAudience indica si la audiencia del token es una de las aceptadas.
// RFC 7519 §4.1.3 admite string o lista, pero ADR 0030 descartó los tickets
// con varias audiencias (un ticket robado abriría varios servicios) e
// identity-api emite siempre un solo valor: una lista de más de un elemento
// se rechaza aunque contenga la propia. Las cadenas vacías nunca valen.
func (v *Verifier) acceptsAudience(aud jwt.ClaimStrings) bool {
	return len(aud) == 1 && aud[0] != "" && slices.Contains(v.audiences, aud[0])
}

// Verify valida firma, algoritmo, iss, aud, exp y que el token sea de roomID.
//
// Un token bien firmado (iss y aud correctos) cuyo único defecto es el exp
// vencido devuelve ErrTokenExpired, pero solo si además pasa las comprobaciones
// de sub, sala y rol: así un token ajeno nunca se distingue de uno inválido.
func (v *Verifier) Verify(token, roomID string) (Claims, error) {
	tc, err := v.parse(token, v.now)
	expired := false
	if errors.Is(err, jwt.ErrTokenExpired) && tc.ExpiresAt != nil {
		// Revalida todo lo demás en el último instante de vigencia.
		exp := tc.ExpiresAt.Time
		if tc, err = v.parse(token, func() time.Time { return exp.Add(-time.Second) }); err == nil {
			expired = true
		}
	}
	if err != nil {
		return Claims{}, fmt.Errorf("%w: %w", ErrInvalidToken, err)
	}
	if tc.Subject == "" {
		return Claims{}, fmt.Errorf("%w: %w", ErrInvalidToken, errMissingSub)
	}
	if tc.RoomID != roomID {
		return Claims{}, ErrRoomMismatch
	}
	switch tc.Role {
	case RoleHost, RoleCohost, RoleParticipant:
	default:
		return Claims{}, fmt.Errorf("%w: %q", ErrUnknownRole, tc.Role)
	}
	if expired {
		return Claims{}, ErrTokenExpired
	}
	return Claims{Sub: tc.Subject, RoomID: tc.RoomID, Role: tc.Role, Nick: tc.Nick, JTI: tc.ID}, nil
}

func (v *Verifier) parse(token string, now func() time.Time) (tokenClaims, error) {
	var tc tokenClaims
	_, err := jwt.ParseWithClaims(token, &tc,
		func(*jwt.Token) (any, error) { return v.secret, nil },
		jwt.WithValidMethods([]string{jwt.SigningMethodHS256.Alg()}),
		jwt.WithIssuer(v.issuer),
		jwt.WithExpirationRequired(),
		jwt.WithTimeFunc(now),
	)
	// La audiencia se comprueba aquí (y no con jwt.WithAudience, que admite
	// una sola) para que también decida al revalidar un token expirado.
	if err == nil && !v.acceptsAudience(tc.Audience) {
		err = errAudience
	}
	return tc, err
}
