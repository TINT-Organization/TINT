package consul

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/caddyserver/caddy/v2"
	"go.uber.org/zap"
)

// watchers holds one watcher per configuration, shared by every handler that uses it and kept
// alive across config reloads (the new config takes it before the old one releases it).
var watchers = caddy.NewUsagePool()

var (
	errNotSynced = errors.New("the registry has not answered yet")
	errStale     = errors.New("the last answer from the registry is too old")
	errNoHealthy = errors.New("no instance passes its health checks")
)

const (
	// warnEvery spaces out the warnings while Consul keeps failing.
	warnEvery = 30 * time.Second
	// maxAnswer bounds the size of a health answer (a few hundred instances fit easily).
	maxAnswer = 4 << 20
)

// healthEntry is the part of an entry of /v1/health/service/<name> that matters here.
type healthEntry struct {
	Node struct {
		Address string `json:"Address"`
	} `json:"Node"`
	Service struct {
		Address string `json:"Address"`
		Port    int    `json:"Port"`
	} `json:"Service"`
}

type watcher struct {
	cfg    watchConfig
	client *http.Client
	logger *zap.Logger
	now    func() time.Time

	mu       sync.RWMutex
	addrs    []string
	lastOK   time.Time
	failing  bool
	lastWarn time.Time

	cancel context.CancelFunc
	done   chan struct{}
}

func newWatcher(cfg watchConfig, logger *zap.Logger) *watcher {
	return &watcher{
		cfg: cfg,
		// Consul answers a blocking query within wait + wait/16 (its jitter); 5 s more of margin.
		client: &http.Client{Timeout: cfg.wait + cfg.wait/16 + 5*time.Second},
		logger: logger,
		now:    time.Now,
		done:   make(chan struct{}),
	}
}

func (w *watcher) start() {
	ctx, cancel := context.WithCancel(context.Background())
	w.cancel = cancel
	go w.run(ctx)
}

// Destruct stops the watcher (caddy.Destructor): the UsagePool calls it when the last handler
// that uses the watcher is cleaned up.
func (w *watcher) Destruct() error {
	w.cancel()
	<-w.done
	return nil
}

func (w *watcher) run(ctx context.Context) {
	defer close(w.done)
	var index uint64
	for {
		addrs, next, err := w.fetch(ctx, index)
		if ctx.Err() != nil {
			return
		}
		if err != nil {
			w.failed(err)
			index = 0
			if !sleep(ctx, w.cfg.retry) {
				return
			}
			continue
		}
		w.update(addrs)
		if next == 0 {
			// Without X-Consul-Index there is nothing to block on: ask again at the retry pace.
			index = 0
			if !sleep(ctx, w.cfg.retry) {
				return
			}
			continue
		}
		if next < index {
			next = 0 // the index went backwards (Consul restarted): read again from scratch
		}
		index = next
	}
}

// fetch reads the passing instances; with index > 0 it is a blocking query that returns when the
// set changes or after wait.
func (w *watcher) fetch(ctx context.Context, index uint64) ([]string, uint64, error) {
	query := url.Values{"passing": {"true"}}
	if index > 0 {
		query.Set("index", strconv.FormatUint(index, 10))
		query.Set("wait", strconv.FormatInt(w.cfg.wait.Milliseconds(), 10)+"ms")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, w.cfg.endpoint+"?"+query.Encode(), nil)
	if err != nil {
		return nil, 0, err
	}
	if w.cfg.token != "" {
		req.Header.Set("X-Consul-Token", w.cfg.token)
	}
	resp, err := w.client.Do(req)
	if err != nil {
		return nil, 0, err
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
		return nil, 0, fmt.Errorf("consul answered %d for %s: %s", resp.StatusCode, w.cfg.service, strings.TrimSpace(string(body)))
	}
	var entries []healthEntry
	if err := json.NewDecoder(io.LimitReader(resp.Body, maxAnswer)).Decode(&entries); err != nil {
		return nil, 0, fmt.Errorf("decoding the instances of %s: %w", w.cfg.service, err)
	}
	next, _ := strconv.ParseUint(resp.Header.Get("X-Consul-Index"), 10, 64)
	return addresses(entries), next, nil
}

// addresses turns health entries into sorted, unique dial addresses (host:port).
func addresses(entries []healthEntry) []string {
	out := make([]string, 0, len(entries))
	for _, e := range entries {
		host := e.Service.Address
		if host == "" {
			host = e.Node.Address
		}
		if host == "" || e.Service.Port <= 0 || e.Service.Port > 65535 {
			continue
		}
		out = append(out, net.JoinHostPort(host, strconv.Itoa(e.Service.Port)))
	}
	slices.Sort(out)
	return slices.Compact(out)
}

func (w *watcher) update(addrs []string) {
	w.mu.Lock()
	changed := w.lastOK.IsZero() || !slices.Equal(w.addrs, addrs)
	recovered := w.failing
	w.addrs, w.lastOK, w.failing = addrs, w.now(), false
	w.mu.Unlock()

	if recovered {
		w.logger.Info("registry reachable again", zap.String("service", w.cfg.service))
	}
	if changed {
		w.logger.Info("healthy instances", zap.String("service", w.cfg.service), zap.Strings("upstreams", addrs))
	}
}

// failed records a failed request and reports whether it was logged.
func (w *watcher) failed(err error) bool {
	w.mu.Lock()
	now := w.now()
	log := !w.failing || now.Sub(w.lastWarn) >= warnEvery
	w.failing = true
	if log {
		w.lastWarn = now
	}
	w.mu.Unlock()

	if log {
		w.logger.Warn("registry unreachable; keeping the last healthy instances",
			zap.String("service", w.cfg.service), zap.Duration("max_stale", w.cfg.maxStale), zap.Error(err))
	}
	return log
}

// healthy returns the current instances (read-only) or why they cannot be used.
func (w *watcher) healthy() ([]string, error) {
	w.mu.RLock()
	defer w.mu.RUnlock()
	var reason error
	switch {
	case w.lastOK.IsZero():
		reason = errNotSynced
	case w.now().Sub(w.lastOK) > w.cfg.maxStale:
		reason = errStale
	case len(w.addrs) == 0:
		reason = errNoHealthy
	default:
		return w.addrs, nil
	}
	return nil, fmt.Errorf("consul %s: %w", w.cfg.service, reason)
}

func sleep(ctx context.Context, d time.Duration) bool {
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}
