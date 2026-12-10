package consul

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"go.uber.org/zap"
)

// fakeConsul imita GET /v1/health/service/<name>: devuelve las instancias con X-Consul-Index y,
// si la petición trae el índice actual, bloquea hasta que cambie el estado o venza `wait`.
type fakeConsul struct {
	mu       sync.Mutex
	index    uint64
	entries  []healthEntry
	status   int
	changed  chan struct{}
	requests []*http.Request
}

func newFakeConsul(entries ...healthEntry) *fakeConsul {
	return &fakeConsul{index: 10, entries: entries, status: http.StatusOK, changed: make(chan struct{})}
}

func (f *fakeConsul) set(index uint64, entries ...healthEntry) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.index, f.entries = index, entries
	close(f.changed)
	f.changed = make(chan struct{})
}

func (f *fakeConsul) fail(status int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.status = status
	close(f.changed)
	f.changed = make(chan struct{})
}

func (f *fakeConsul) recorded() []*http.Request {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]*http.Request(nil), f.requests...)
}

func (f *fakeConsul) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	f.requests = append(f.requests, r.Clone(r.Context()))
	current, changed := f.index, f.changed
	f.mu.Unlock()

	if asked, _ := strconv.ParseUint(r.URL.Query().Get("index"), 10, 64); asked != 0 && asked == current {
		wait, _ := time.ParseDuration(r.URL.Query().Get("wait"))
		select {
		case <-changed:
		case <-time.After(wait):
		case <-r.Context().Done():
			return
		}
	}

	f.mu.Lock()
	defer f.mu.Unlock()
	if f.status != http.StatusOK {
		http.Error(w, "ACL not found", f.status)
		return
	}
	w.Header().Set("X-Consul-Index", strconv.FormatUint(f.index, 10))
	_ = json.NewEncoder(w).Encode(f.entries)
}

func instance(serviceAddr, nodeAddr string, port int) healthEntry {
	var e healthEntry
	e.Service.Address, e.Node.Address, e.Service.Port = serviceAddr, nodeAddr, port
	return e
}

func testConfig(endpoint string) watchConfig {
	return watchConfig{
		endpoint: endpoint + "/v1/health/service/identity-api",
		service:  "identity-api",
		token:    "test-token-aaaa",
		wait:     200 * time.Millisecond,
		maxStale: time.Second,
		retry:    20 * time.Millisecond,
	}
}

func startWatcher(t *testing.T, cfg watchConfig) *watcher {
	t.Helper()
	w := newWatcher(cfg, zap.NewNop())
	w.start()
	t.Cleanup(func() { _ = w.Destruct() })
	return w
}

// eventually repite cond hasta que se cumpla o pasen 2 s.
func eventually(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("no se cumplió a tiempo: %s", what)
}

func healthyEquals(w *watcher, want ...string) func() bool {
	return func() bool {
		got, err := w.healthy()
		return err == nil && strings.Join(got, ",") == strings.Join(want, ",")
	}
}

func TestWatcherServesOnlyThePassingInstancesConsulReturns(t *testing.T) {
	fake := newFakeConsul(instance("172.20.0.6", "", 8081), instance("", "172.20.0.5", 8081))
	server := httptest.NewServer(fake)
	defer server.Close()

	w := startWatcher(t, testConfig(server.URL))
	eventually(t, "lista inicial", healthyEquals(w, "172.20.0.5:8081", "172.20.0.6:8081"))

	first := fake.recorded()[0]
	if first.URL.Path != "/v1/health/service/identity-api" {
		t.Fatalf("ruta = %q", first.URL.Path)
	}
	if first.URL.Query().Get("passing") != "true" {
		t.Fatalf("debe pedir solo instancias sanas: %q", first.URL.RawQuery)
	}
	if first.URL.Query().Has("index") {
		t.Fatalf("la primera lectura no bloquea: %q", first.URL.RawQuery)
	}
	if got := first.Header.Get("X-Consul-Token"); got != "test-token-aaaa" {
		t.Fatalf("X-Consul-Token = %q", got)
	}
}

func TestWatcherFollowsChangesWithBlockingQueries(t *testing.T) {
	fake := newFakeConsul(instance("172.20.0.5", "", 8081))
	server := httptest.NewServer(fake)
	defer server.Close()

	w := startWatcher(t, testConfig(server.URL))
	eventually(t, "lista inicial", healthyEquals(w, "172.20.0.5:8081"))
	eventually(t, "consulta bloqueante en curso", func() bool { return len(fake.recorded()) >= 2 })

	fake.set(11, instance("172.20.0.5", "", 8081), instance("172.20.0.7", "", 8081))
	eventually(t, "réplica nueva", healthyEquals(w, "172.20.0.5:8081", "172.20.0.7:8081"))

	blocking := fake.recorded()[1].URL.Query()
	if blocking.Get("index") != "10" || blocking.Get("wait") != "200ms" {
		t.Fatalf("la segunda lectura debe bloquear con index y wait: %v", blocking)
	}
}

func TestWatcherKeepsTheLastHealthyListUntilItIsTooOld(t *testing.T) {
	fake := newFakeConsul(instance("172.20.0.5", "", 8081))
	server := httptest.NewServer(fake)
	defer server.Close()

	w := startWatcher(t, testConfig(server.URL))
	eventually(t, "lista inicial", healthyEquals(w, "172.20.0.5:8081"))

	fake.fail(http.StatusInternalServerError)
	eventually(t, "falla registrada", func() bool {
		w.mu.RLock()
		defer w.mu.RUnlock()
		return w.failing
	})
	if got, err := w.healthy(); err != nil || len(got) != 1 {
		t.Fatalf("con Consul caído se sigue usando la última lista sana: %v %v", got, err)
	}

	w.mu.Lock()
	w.lastOK = time.Now().Add(-2 * time.Second) // más viejo que max_stale (1 s)
	w.mu.Unlock()
	if _, err := w.healthy(); !errors.Is(err, errStale) {
		t.Fatalf("una lista vieja no se usa: %v", err)
	}
}

func TestWatcherRecoversWhenConsulAnswersAgain(t *testing.T) {
	fake := newFakeConsul(instance("172.20.0.5", "", 8081))
	fake.status = http.StatusForbidden
	server := httptest.NewServer(fake)
	defer server.Close()

	w := startWatcher(t, testConfig(server.URL))
	eventually(t, "falla registrada", func() bool { return len(fake.recorded()) >= 2 })
	if _, err := w.healthy(); !errors.Is(err, errNotSynced) {
		t.Fatalf("sin respuesta válida no hay lista: %v", err)
	}

	fake.mu.Lock()
	fake.status = http.StatusOK
	fake.mu.Unlock()
	eventually(t, "lista tras recuperarse", healthyEquals(w, "172.20.0.5:8081"))
}

func TestWatcherReportsWhenNoInstanceIsHealthy(t *testing.T) {
	server := httptest.NewServer(newFakeConsul())
	defer server.Close()

	w := startWatcher(t, testConfig(server.URL))
	eventually(t, "respuesta vacía", func() bool {
		_, err := w.healthy()
		return errors.Is(err, errNoHealthy)
	})
}

func TestWatcherWithoutAnswerIsNotSynced(t *testing.T) {
	server := httptest.NewServer(http.NotFoundHandler())
	server.Close() // nadie escucha: cada intento falla al conectar

	w := startWatcher(t, testConfig(server.URL))
	time.Sleep(50 * time.Millisecond)
	if _, err := w.healthy(); !errors.Is(err, errNotSynced) {
		t.Fatalf("err = %v", err)
	}
}

func TestWatcherStartsOverWhenTheIndexGoesBackwards(t *testing.T) {
	fake := newFakeConsul(instance("172.20.0.5", "", 8081))
	server := httptest.NewServer(fake)
	defer server.Close()

	w := startWatcher(t, testConfig(server.URL))
	eventually(t, "lista inicial", healthyEquals(w, "172.20.0.5:8081"))
	eventually(t, "consulta bloqueante", func() bool { return len(fake.recorded()) >= 2 })

	fake.set(3, instance("172.20.0.9", "", 8081)) // Consul reinició: el índice baja
	eventually(t, "lista tras el reinicio", healthyEquals(w, "172.20.0.9:8081"))
	eventually(t, "relectura sin índice", func() bool {
		for _, r := range fake.recorded()[2:] {
			if !r.URL.Query().Has("index") {
				return true
			}
		}
		return false
	})
}

func TestWatcherPollsWhenConsulSendsNoIndex(t *testing.T) {
	var calls int
	var mu sync.Mutex
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		calls++
		mu.Unlock()
		if r.URL.Query().Has("index") {
			t.Errorf("sin X-Consul-Index no se puede bloquear: %q", r.URL.RawQuery)
		}
		_ = json.NewEncoder(w).Encode([]healthEntry{instance("172.20.0.5", "", 8081)})
	}))
	defer server.Close()

	w := startWatcher(t, testConfig(server.URL))
	eventually(t, "varias lecturas al ritmo de retry", func() bool {
		mu.Lock()
		defer mu.Unlock()
		return calls >= 3
	})
	if got, err := w.healthy(); err != nil || len(got) != 1 {
		t.Fatalf("%v %v", got, err)
	}
}

func TestWatcherStopsPromptlyEvenDuringABlockingQuery(t *testing.T) {
	fake := newFakeConsul(instance("172.20.0.5", "", 8081))
	server := httptest.NewServer(fake)
	defer server.Close()
	cfg := testConfig(server.URL)
	cfg.wait = time.Minute

	w := newWatcher(cfg, zap.NewNop())
	w.start()
	eventually(t, "consulta bloqueante", func() bool { return len(fake.recorded()) >= 2 })

	done := make(chan struct{})
	go func() { _ = w.Destruct(); close(done) }()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("Destruct debe cortar la consulta bloqueante")
	}
}

func TestFetchRejectsUndecodableAnswers(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte("not json"))
	}))
	defer server.Close()

	w := newWatcher(testConfig(server.URL), zap.NewNop())
	if _, _, err := w.fetch(context.Background(), 0); err == nil || !strings.Contains(err.Error(), "identity-api") {
		t.Fatalf("err = %v", err)
	}
}

func TestFetchExplainsNonOKAnswers(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		http.Error(w, "Permission denied", http.StatusForbidden)
	}))
	defer server.Close()

	w := newWatcher(testConfig(server.URL), zap.NewNop())
	_, _, err := w.fetch(context.Background(), 0)
	if err == nil || !strings.Contains(err.Error(), "403") || !strings.Contains(err.Error(), "Permission denied") {
		t.Fatalf("err = %v", err)
	}
}

func TestAddressesPreferTheServiceAddressAndSkipBrokenEntries(t *testing.T) {
	got := addresses([]healthEntry{
		instance("172.20.0.6", "10.0.0.1", 8081),
		instance("", "172.20.0.5", 8081),
		instance("172.20.0.6", "", 8081), // duplicada
		instance("172.20.0.7", "", 0),    // sin puerto
		instance("", "", 8081),           // sin dirección
		instance("fd00::7", "", 8081),
	})
	want := "172.20.0.5:8081,172.20.0.6:8081,[fd00::7]:8081"
	if strings.Join(got, ",") != want {
		t.Fatalf("addresses = %v, want %s", got, want)
	}
}

func TestRepeatedFailuresAreLoggedSparingly(t *testing.T) {
	w := newWatcher(testConfig("http://127.0.0.1:1"), zap.NewNop())
	now := time.Unix(1000, 0)
	w.now = func() time.Time { return now }

	if !w.failed(errors.New("boom")) {
		t.Fatal("la primera falla se registra")
	}
	now = now.Add(time.Second)
	if w.failed(errors.New("boom")) {
		t.Fatal("una falla repetida enseguida no se vuelve a registrar")
	}
	now = now.Add(warnEvery)
	if !w.failed(errors.New("boom")) {
		t.Fatal("tras warnEvery se vuelve a avisar")
	}
}
