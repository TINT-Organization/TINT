// Package server define las rutas HTTP de social-core.
package server

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/HanamDavid/tint-monorepo/services/social-core/internal/analytics"
	"github.com/HanamDavid/tint-monorepo/services/social-core/internal/auth"
	"github.com/HanamDavid/tint-monorepo/services/social-core/internal/chat"
	"github.com/HanamDavid/tint-monorepo/services/social-core/internal/moderation"
	"github.com/HanamDavid/tint-monorepo/services/social-core/internal/polls"
	"github.com/HanamDavid/tint-monorepo/services/social-core/internal/reactions"
	"github.com/HanamDavid/tint-monorepo/services/social-core/internal/recap"
	"github.com/HanamDavid/tint-monorepo/services/social-core/internal/socialevent"
	"github.com/HanamDavid/tint-monorepo/services/social-core/internal/trivia"
)

const defaultAddr = ":8082"

// analyticsBuffer es la cola del emisor de analítica: si Redis se atrasa
// más de esto, los eventos se descartan (y se cuentan) en vez de bloquear.
const analyticsBuffer = 4096

// defaultOrigins son los orígenes del frontend en desarrollo (Vite).
const defaultOrigins = "localhost:5173,127.0.0.1:5173"

const (
	defaultReactionLimit    = reactions.MaxPerSecond
	defaultReactionIPLimit  = reactions.MaxPerSecond
	defaultReactionWindow   = time.Second
	reactionLimitEnv        = "SOCIAL_REACTION_LIMIT"
	reactionIPLimitEnv      = "SOCIAL_REACTION_IP_LIMIT"
	reactionWindowMillisEnv = "SOCIAL_REACTION_WINDOW_MS"
)

var (
	// ErrMissingSecret indica que no se configuró JWT_SECRET.
	ErrMissingSecret = auth.ErrMissingSecret
	// ErrEmptyAudience indica JWT_AUDIENCE definida pero vacía.
	ErrEmptyAudience = errors.New("JWT_AUDIENCE está definida pero vacía")
)

// Addr resuelve la dirección de escucha a partir del entorno.
func Addr(getenv func(string) string) string {
	if addr := getenv("SOCIAL_CORE_ADDR"); addr != "" {
		return addr
	}
	return defaultAddr
}

// Run arranca el servidor HTTP y bloquea hasta que falle. lookup es
// os.LookupEnv (inyectable en pruebas). Falla rápido, sin arrancar, si
// JWT_SECRET es inseguro o JWT_AUDIENCE está definida pero vacía.
func Run(lookup func(string) (string, bool)) error {
	getenv := func(k string) string { v, _ := lookup(k); return v }
	if err := checkEnv(lookup); err != nil {
		return err
	}
	addr := Addr(getenv)
	deps := DefaultDeps(getenv)
	if deps.analytics != nil {
		go deps.analytics.Run(context.Background())
	}
	if deps.chatMeta != nil {
		go deps.chatMeta.recorder.Run(context.Background())
		go deps.chatMeta.writer.Run(context.Background())
	}
	slog.Info("social-core escuchando", "addr", addr)
	return http.ListenAndServe(addr, NewRouterWithDeps(deps))
}

// checkEnv valida la configuración de seguridad antes de arrancar.
func checkEnv(lookup func(string) (string, bool)) error {
	secret, _ := lookup("JWT_SECRET")
	if err := auth.CheckSecret(secret); err != nil {
		return err
	}
	if aud, ok := lookup("JWT_AUDIENCE"); ok && strings.TrimSpace(aud) == "" {
		return ErrEmptyAudience
	}
	return nil
}

// DefaultDeps cablea memoria o Redis según REDIS_URL.
func DefaultDeps(getenv func(string) string) *Deps {
	hub := chat.NewHub()
	var history chat.Store = chat.NewMemoryStore(0)
	var store *chat.RedisStore
	if url := getenv("REDIS_URL"); url != "" {
		// Redis guarda ChatRESTLimit mensajes (GET …/chat); el WebSocket
		// sigue enviando los HistoryLimit más recientes.
		if rs, err := chat.NewRedisStore(url, ChatRESTLimit, 0); err == nil {
			history = rs
			store = rs
		}
	}
	d := &Deps{
		Hub:               hub,
		History:           history,
		JWTSecret:         getenv("JWT_SECRET"),
		JWTIssuer:         or(getenv("JWT_ISSUER"), auth.DefaultIssuer),
		JWTAudience:       or(strings.TrimSpace(getenv("JWT_AUDIENCE")), auth.DefaultAudience),
		JWTLegacyAudience: strings.TrimSpace(getenv("JWT_LEGACY_AUDIENCE")),
		AllowedOrigins:    splitList(or(getenv("ALLOWED_ORIGINS"), defaultOrigins)),
		ReactionBuckets:   reactions.NewBuckets(),
		ReactionLimit:     configuredLimiter(getenv, reactionLimitEnv, defaultReactionLimit, defaultReactionWindow),
		ReactionIPLimit:   configuredLimiter(getenv, reactionIPLimitEnv, defaultReactionIPLimit, defaultReactionWindow),
	}
	if store != nil {
		st := store
		d.Publish = func(ctx context.Context, roomID string, msg socialevent.ChatMessage) error {
			return st.Publish(ctx, roomID, msg)
		}
		d.Subscribe = func(ctx context.Context, roomID string) (<-chan chat.Inbound, func()) {
			return st.Subscribe(ctx, roomID)
		}
		d.IsRevoked = st.IsRevoked
		d.IsRoomClosed = st.IsRoomClosed
		d.IsLive = st.IsLive
		d.StreamStartedAt = st.StreamStartedAt
		d.PublishReaction = st.PublishReaction
		d.PublishRaw = st.PublishRaw
		d.Polls = polls.NewStore(st.Client(), chat.HistoryTTL)
		d.Moderation = moderation.NewStore(st.Client(), chat.HistoryTTL)
		d.Trivia = trivia.NewStore(st.Client(), chat.HistoryTTL)
		rc := recap.NewStore(st.Client(), chat.HistoryTTL)
		d.Recap = rc
		d.OnPollCreated = func(ctx context.Context, roomID string) {
			_ = rc.RecordPoll(ctx, roomID)
		}
		d.useAnalytics(analytics.New(st.Client(), analyticsBuffer))
		// Los metadatos del chat necesitan la cola en Redis (ADR 0025).
		d.useChatMeta(getenv, st.Client())
	}
	return d
}

func configuredLimiter(getenv func(string) string, limitEnv string, defaultLimit int, defaultWindow time.Duration) *reactions.Limiter {
	limit := defaultLimit
	if raw := getenv(limitEnv); raw != "" {
		if parsed, err := strconv.Atoi(raw); err == nil && parsed > 0 {
			limit = parsed
		}
	}
	window := defaultWindow
	if raw := getenv(reactionWindowMillisEnv); raw != "" {
		if parsed, err := strconv.Atoi(raw); err == nil && parsed > 0 {
			window = time.Duration(parsed) * time.Millisecond
		}
	}
	return reactions.NewLimiterWith(limit, window)
}

// useAnalytics cablea el emisor: chat_message, presence, reaction y
// trivia_answer. Sin
// emisor (modo memoria) los Track* quedan en nil y no se publica nada.
func (d *Deps) useAnalytics(em *analytics.Emitter) {
	d.analytics = em
	d.TrackChat = func(m analytics.ChatMessage) { em.EmitChat(m) }
	d.TrackPresence = func(p analytics.Presence) { em.EmitPresence(p) }
	d.TrackReaction = func(r analytics.Reaction) { em.EmitReaction(r) }
	d.TrackTrivia = func(a analytics.TriviaAnswer) { em.EmitTrivia(a) }
}

func or(v, def string) string {
	if v == "" {
		return def
	}
	return v
}

func splitList(raw string) []string {
	var out []string
	for _, p := range strings.Split(raw, ",") {
		if p = strings.TrimSpace(p); p != "" {
			out = append(out, p)
		}
	}
	return out
}

// NewRouter construye el router HTTP del servicio.
func NewRouter() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", healthz)
	return mux
}

func healthz(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(map[string]string{"status": "ok", "service": "social-core"})
}
