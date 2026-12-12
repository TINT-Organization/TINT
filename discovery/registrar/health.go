package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync"
	"time"
)

// Health is the registrar's liveness probe for /healthz (ADR 0021): healthy while its reconcile
// loop keeps completing passes, whether or not Consul answers (a liveness probe does not depend
// on other services, and restarting the registrar would not bring Consul back). The body also
// says whether the last pass could update the registry.
type Health struct {
	mu        sync.RWMutex
	now       func() time.Time
	maxAge    time.Duration
	lastPass  time.Time
	lastError string
	instances int
}

// NewHealth reports the loop as stalled when no pass completed within maxAge.
func NewHealth(maxAge time.Duration) *Health {
	return &Health{now: time.Now, maxAge: maxAge}
}

// Record notes a completed pass and, if it failed, why Consul could not be updated.
func (h *Health) Record(instances int, err error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.lastPass = h.now()
	if err != nil {
		h.lastError = err.Error()
		return
	}
	h.lastError, h.instances = "", instances
}

func (h *Health) ServeHTTP(w http.ResponseWriter, _ *http.Request) {
	h.mu.RLock()
	alive := !h.lastPass.IsZero() && h.now().Sub(h.lastPass) <= h.maxAge
	body := map[string]any{"status": "ok", "service": "registrar", "consul": "ok", "instances": h.instances}
	if h.lastError != "" {
		body["consul"] = "error"
		body["error"] = h.lastError
	}
	if !alive {
		body["status"] = "degraded"
		body["error"] = fmt.Sprintf("no reconciliation pass completed in the last %s", h.maxAge)
	}
	h.mu.RUnlock()

	w.Header().Set("Content-Type", "application/json")
	if !alive {
		w.WriteHeader(http.StatusServiceUnavailable)
	}
	_ = json.NewEncoder(w).Encode(body)
}

// probe is the container healthcheck (`registrar -healthcheck`): the image has no shell or curl.
// It returns the body of /healthz, which the observability smoke test reads.
func probe(client *http.Client, port int) (string, error) {
	resp, err := client.Get(fmt.Sprintf("http://127.0.0.1:%d/healthz", port))
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 4096))
	if err != nil {
		return "", err
	}
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("/healthz answered %d: %s", resp.StatusCode, strings.TrimSpace(string(body)))
	}
	return string(body), nil
}
