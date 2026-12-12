package main

import (
	"context"
	"errors"
	"net"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"
)

// fakeDNS hace de DNS de Docker: el nombre de un servicio resuelve a las IP de sus contenedores.
type fakeDNS struct {
	mu      sync.Mutex
	records map[string][]string
	fail    map[string]error
}

func (f *fakeDNS) LookupHost(_ context.Context, host string) ([]string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.fail[host]; err != nil {
		return nil, err
	}
	ips, ok := f.records[host]
	if !ok {
		return nil, &net.DNSError{Err: "no such host", Name: host, IsNotFound: true}
	}
	return ips, nil
}

// fakeRegistry hace de agente de Consul: guarda lo registrado y registra cada llamada.
type fakeRegistry struct {
	services    map[string]agentService
	calls       []string
	listErr     error
	registerErr error
}

func newFakeRegistry() *fakeRegistry { return &fakeRegistry{services: map[string]agentService{}} }

func (f *fakeRegistry) Owned(context.Context) (map[string]agentService, error) {
	if f.listErr != nil {
		return nil, f.listErr
	}
	out := map[string]agentService{}
	for id, s := range f.services {
		if s.Meta[ownerKey] == ownerValue {
			out[id] = s
		}
	}
	return out, nil
}

func (f *fakeRegistry) Register(_ context.Context, r registration) error {
	f.calls = append(f.calls, "register "+r.ID)
	if f.registerErr != nil {
		return f.registerErr
	}
	f.services[r.ID] = agentService{ID: r.ID, Service: r.Name, Address: r.Address, Port: r.Port, Meta: r.Meta}
	return nil
}

func (f *fakeRegistry) Deregister(_ context.Context, id string) error {
	f.calls = append(f.calls, "deregister "+id)
	delete(f.services, id)
	return nil
}

func (f *fakeRegistry) ids() string {
	ids := make([]string, 0, len(f.services))
	for id := range f.services {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	return strings.Join(ids, " ")
}

func testRegistrar(dns *fakeDNS, registry *fakeRegistry) *Registrar {
	cfg := Config{
		Services:        []ServiceSpec{{"identity-api", 8081, "/api/v1/healthz"}, {"web", 5173, "/healthz"}},
		CheckInterval:   time.Second,
		CheckTimeout:    time.Second,
		CheckFailures:   2,
		DeregisterAfter: time.Minute,
	}
	return &Registrar{cfg: cfg, resolver: dns, registry: registry}
}

func TestReconcileRegistersEveryRunningInstanceWithItsHealthCheck(t *testing.T) {
	dns := &fakeDNS{records: map[string][]string{
		"identity-api": {"172.20.0.6", "172.20.0.5", "fd00::5"}, // IPv6 se ignora: Consul y Caddy usan IPv4
		"web":          {"172.20.0.9"},
	}}
	registry := newFakeRegistry()
	r := testRegistrar(dns, registry)

	var registered []registration
	r.registry = &recordingRegistry{fakeRegistry: registry, seen: &registered}
	result, err := r.Reconcile(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(result.Registered, " "); got != "identity-api-172.20.0.5 identity-api-172.20.0.6 web-172.20.0.9" {
		t.Fatalf("registradas = %s", got)
	}
	reg := registered[0]
	if reg.Name != "identity-api" || reg.Address != "172.20.0.5" || reg.Port != 8081 {
		t.Fatalf("registro = %+v", reg)
	}
	if reg.Meta[ownerKey] != ownerValue || reg.Meta[specKey] != "8081/api/v1/healthz" {
		t.Fatalf("meta = %v", reg.Meta)
	}
	c := reg.Check
	if c.HTTP != "http://172.20.0.5:8081/api/v1/healthz" || c.Method != "GET" || c.Interval != "1s" || c.Timeout != "1s" ||
		c.FailuresBeforeCritical != 2 || c.DeregisterCriticalServiceAfter != "1m0s" {
		t.Fatalf("check = %+v", c)
	}
}

type recordingRegistry struct {
	*fakeRegistry
	seen *[]registration
}

func (r *recordingRegistry) Register(ctx context.Context, reg registration) error {
	*r.seen = append(*r.seen, reg)
	return r.fakeRegistry.Register(ctx, reg)
}

func TestReconcileIsIdempotent(t *testing.T) {
	dns := &fakeDNS{records: map[string][]string{"identity-api": {"172.20.0.5"}, "web": {"172.20.0.9"}}}
	registry := newFakeRegistry()
	r := testRegistrar(dns, registry)

	if _, err := r.Reconcile(context.Background()); err != nil {
		t.Fatal(err)
	}
	registry.calls = nil
	result, err := r.Reconcile(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if len(registry.calls) != 0 || len(result.Registered) != 0 {
		t.Fatalf("sin cambios no se vuelve a registrar (reiniciaría el chequeo): %v", registry.calls)
	}
}

func TestTheFirstPassRefreshesTheRegistrationsItFinds(t *testing.T) {
	dns := &fakeDNS{records: map[string][]string{"identity-api": {"172.20.0.5"}, "web": {"172.20.0.9"}}}
	registry := newFakeRegistry()
	_, _ = testRegistrar(dns, registry).Reconcile(context.Background()) // un registrador anterior

	restarted := testRegistrar(dns, registry) // p. ej. recreado con un token rotado
	registry.calls = nil
	if _, err := restarted.Reconcile(context.Background()); err != nil {
		t.Fatal(err)
	}
	if strings.Join(registry.calls, " ") != "register identity-api-172.20.0.5 register web-172.20.0.9" {
		t.Fatalf("la primera pasada registra de nuevo con su token: %v", registry.calls)
	}
	registry.calls = nil
	_, _ = restarted.Reconcile(context.Background())
	if len(registry.calls) != 0 {
		t.Fatalf("después ya no reescribe lo que no cambió: %v", registry.calls)
	}
}

func TestTheRefreshIsPerService(t *testing.T) {
	// Un servicio sin contenedores (su nombre no resuelve) no debe dejar a los demás reescribiéndose en
	// cada pasada: medido con un stack reducido, se reescribían todas las instancias cada vez.
	dns := &fakeDNS{records: map[string][]string{"identity-api": {"172.20.0.5"}, "web": {"172.20.0.9"}}}
	registry := newFakeRegistry()
	_, _ = testRegistrar(dns, registry).Reconcile(context.Background()) // un registrador anterior

	restarted := testRegistrar(dns, registry)
	dns.fail = map[string]error{"web": &net.DNSError{Err: "i/o timeout", Name: "web", IsTimeout: true}}
	registry.calls = nil
	_, _ = restarted.Reconcile(context.Background())
	if strings.Join(registry.calls, " ") != "register identity-api-172.20.0.5" {
		t.Fatalf("refresca los servicios que resolvió: %v", registry.calls)
	}

	dns.fail = nil
	registry.calls = nil
	_, _ = restarted.Reconcile(context.Background())
	if strings.Join(registry.calls, " ") != "register web-172.20.0.9" {
		t.Fatalf("web se refresca cuando resuelve; identity-api ya no se reescribe: %v", registry.calls)
	}
	registry.calls = nil
	_, _ = restarted.Reconcile(context.Background())
	if len(registry.calls) != 0 {
		t.Fatalf("sin cambios no se escribe nada: %v", registry.calls)
	}
}

func TestTheRefreshIsRetriedAfterAFailedWrite(t *testing.T) {
	dns := &fakeDNS{records: map[string][]string{"identity-api": {"172.20.0.5"}, "web": {"172.20.0.9"}}}
	registry := newFakeRegistry()
	r := testRegistrar(dns, registry)
	registry.registerErr = errors.New("Consul no responde")
	_, _ = r.Reconcile(context.Background())

	registry.registerErr = nil
	registry.calls = nil
	_, _ = r.Reconcile(context.Background())
	if strings.Join(registry.calls, " ") != "register identity-api-172.20.0.5 register web-172.20.0.9" {
		t.Fatalf("lo que no se pudo escribir se reintenta: %v", registry.calls)
	}
}

// gateDNS deja entrar cada consulta y la retiene hasta que se abre release: si el registrador
// resolviera los servicios uno tras otro, la segunda consulta nunca llegaría con la primera retenida.
type gateDNS struct {
	*fakeDNS
	arrived   chan string
	release   chan struct{}
	deadlines chan time.Duration
}

func (g *gateDNS) LookupHost(ctx context.Context, host string) ([]string, error) {
	if deadline, ok := ctx.Deadline(); ok {
		g.deadlines <- time.Until(deadline)
	}
	g.arrived <- host
	select {
	case <-g.release:
	case <-ctx.Done():
		return nil, ctx.Err()
	}
	return g.fakeDNS.LookupHost(ctx, host)
}

func TestServicesAreResolvedConcurrentlyWithABoundedLookup(t *testing.T) {
	// Docker reenvía al DNS del host el nombre de un servicio sin contenedores, y la respuesta puede
	// tardar segundos (medido: de 0,5 s a más de 2 s). En serie, seis nombres así hacían que cada
	// pasada tardara ~12 s y una réplica nueva tardara 8 s en registrarse.
	dns := &gateDNS{
		fakeDNS:   &fakeDNS{records: map[string][]string{"identity-api": {"172.20.0.5"}, "web": {"172.20.0.9"}}},
		arrived:   make(chan string, 2),
		release:   make(chan struct{}),
		deadlines: make(chan time.Duration, 2),
	}
	registry := newFakeRegistry()
	r := &Registrar{cfg: testRegistrar(nil, nil).cfg, resolver: dns, registry: registry}

	done := make(chan error, 1)
	go func() {
		_, err := r.Reconcile(context.Background())
		done <- err
	}()
	for i := 0; i < 2; i++ {
		select {
		case <-dns.arrived:
		case <-time.After(dnsTimeout / 2):
			t.Fatal("las consultas de DNS van una tras otra")
		}
	}
	close(dns.release)
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if registry.ids() != "identity-api-172.20.0.5 web-172.20.0.9" {
		t.Fatalf("registro = %s", registry.ids())
	}
	for i := 0; i < 2; i++ {
		if left := <-dns.deadlines; left > time.Second {
			t.Fatalf("cada consulta tiene como mucho 1 s: %s", left)
		}
	}
}

func TestReconcileFollowsScaleOutAndScaleIn(t *testing.T) {
	dns := &fakeDNS{records: map[string][]string{"identity-api": {"172.20.0.5"}, "web": {"172.20.0.9"}}}
	registry := newFakeRegistry()
	r := testRegistrar(dns, registry)
	_, _ = r.Reconcile(context.Background())

	dns.records["identity-api"] = []string{"172.20.0.5", "172.20.0.7"} // --scale identity-api=2
	result, _ := r.Reconcile(context.Background())
	if strings.Join(result.Registered, " ") != "identity-api-172.20.0.7" {
		t.Fatalf("escalar: %+v", result)
	}

	dns.records["identity-api"] = []string{"172.20.0.7"} // la réplica .5 se detuvo
	result, _ = r.Reconcile(context.Background())
	if strings.Join(result.Deregistered, " ") != "identity-api-172.20.0.5" {
		t.Fatalf("detener: %+v", result)
	}
	if registry.ids() != "identity-api-172.20.0.7 web-172.20.0.9" {
		t.Fatalf("registro = %s", registry.ids())
	}
}

func TestReconcileDeregistersAServiceWithoutContainers(t *testing.T) {
	dns := &fakeDNS{records: map[string][]string{"identity-api": {"172.20.0.5"}, "web": {"172.20.0.9"}}}
	registry := newFakeRegistry()
	r := testRegistrar(dns, registry)
	_, _ = r.Reconcile(context.Background())

	delete(dns.records, "web") // docker compose stop web: el DNS responde NXDOMAIN
	result, err := r.Reconcile(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(result.Deregistered, " ") != "web-172.20.0.9" {
		t.Fatalf("result = %+v", result)
	}
}

func TestReconcileKeepsRegistrationsWhenDNSFailsTransiently(t *testing.T) {
	dns := &fakeDNS{records: map[string][]string{"identity-api": {"172.20.0.5"}, "web": {"172.20.0.9"}}}
	registry := newFakeRegistry()
	r := testRegistrar(dns, registry)
	_, _ = r.Reconcile(context.Background())

	dns.fail = map[string]error{"web": &net.DNSError{Err: "i/o timeout", Name: "web", IsTimeout: true}}
	result, err := r.Reconcile(context.Background())
	if err != nil {
		t.Fatalf("un fallo de DNS no es un fallo del registro: %v", err)
	}
	if strings.Join(result.Skipped, " ") != "web" || len(result.Deregistered) != 0 {
		t.Fatalf("result = %+v", result)
	}
	if !strings.Contains(registry.ids(), "web-172.20.0.9") {
		t.Fatal("ante un DNS que no responde no se da de baja a nadie")
	}
}

func TestReconcileReRegistersWhenTheSpecChanges(t *testing.T) {
	dns := &fakeDNS{records: map[string][]string{"identity-api": {"172.20.0.5"}, "web": {"172.20.0.9"}}}
	registry := newFakeRegistry()
	r := testRegistrar(dns, registry)
	_, _ = r.Reconcile(context.Background())

	r.cfg.Services[1].HealthPath = "/readyz"
	result, _ := r.Reconcile(context.Background())
	if strings.Join(result.Registered, " ") != "web-172.20.0.9" {
		t.Fatalf("result = %+v", result)
	}
}

func TestReconcileRemovesItsRegistrationsOfServicesNoLongerManaged(t *testing.T) {
	dns := &fakeDNS{records: map[string][]string{"identity-api": {"172.20.0.5"}, "web": {"172.20.0.9"}}}
	registry := newFakeRegistry()
	registry.services["legacy-172.20.0.3"] = agentService{ID: "legacy-172.20.0.3", Service: "legacy", Meta: map[string]string{ownerKey: ownerValue}}
	registry.services["manual-1"] = agentService{ID: "manual-1", Service: "manual"} // de otro: no se toca
	r := testRegistrar(dns, registry)

	result, err := r.Reconcile(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(result.Deregistered, " ") != "legacy-172.20.0.3" {
		t.Fatalf("result = %+v", result)
	}
	if !strings.Contains(registry.ids(), "manual-1") {
		t.Fatal("solo se dan de baja los registros propios")
	}
}

func TestReconcileFailsWhenConsulIsUnreachable(t *testing.T) {
	registry := newFakeRegistry()
	registry.listErr = errors.New("connection refused")
	r := testRegistrar(&fakeDNS{}, registry)
	if _, err := r.Reconcile(context.Background()); err == nil || !strings.Contains(err.Error(), "connection refused") {
		t.Fatalf("err = %v", err)
	}
}

func TestReconcileReportsRegistrationErrorsButKeepsGoing(t *testing.T) {
	dns := &fakeDNS{records: map[string][]string{"identity-api": {"172.20.0.5"}, "web": {"172.20.0.9"}}}
	registry := newFakeRegistry()
	registry.registerErr = errors.New("403 Permission denied")
	r := testRegistrar(dns, registry)

	_, err := r.Reconcile(context.Background())
	if err == nil || !strings.Contains(err.Error(), "403") {
		t.Fatalf("err = %v", err)
	}
	if len(registry.calls) != 2 {
		t.Fatalf("intenta todos los servicios aunque uno falle: %v", registry.calls)
	}
}
