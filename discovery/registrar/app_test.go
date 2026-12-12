package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// agentAPI is an in-memory Consul agent: just the part of /v1/agent the registrar uses.
type agentAPI struct {
	mu       sync.Mutex
	services map[string]agentService
}

func (a *agentAPI) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	a.mu.Lock()
	defer a.mu.Unlock()
	switch {
	case r.Method == http.MethodGet && r.URL.Path == "/v1/agent/services":
		_ = json.NewEncoder(w).Encode(a.services)
	case r.Method == http.MethodPut && r.URL.Path == "/v1/agent/service/register":
		var reg registration
		if err := json.NewDecoder(r.Body).Decode(&reg); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		a.services[reg.ID] = agentService{ID: reg.ID, Service: reg.Name, Address: reg.Address, Port: reg.Port, Meta: reg.Meta}
	case r.Method == http.MethodPut && strings.HasPrefix(r.URL.Path, "/v1/agent/service/deregister/"):
		delete(a.services, strings.TrimPrefix(r.URL.Path, "/v1/agent/service/deregister/"))
	default:
		http.NotFound(w, r)
	}
}

func (a *agentAPI) has(id string) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	_, ok := a.services[id]
	return ok
}

// syncBuffer is a bytes.Buffer safe to read while another goroutine logs into it.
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

func eventually(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("no se cumplió a tiempo: %s", what)
}

func freePort(t *testing.T) int {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	return l.Addr().(*net.TCPAddr).Port
}

func healthcheck(port int) (int, string) {
	code, _, stderr := healthcheckOutput(port)
	return code, stderr
}

func healthcheckOutput(port int) (int, string, string) {
	var stdout, stderr bytes.Buffer
	code := run(context.Background(), []string{"-healthcheck"}, env(map[string]string{"REGISTRAR_PORT": strconv.Itoa(port)}), &stdout, &stderr)
	return code, stdout.String(), stderr.String()
}

func TestRunKeepsTheRunningInstancesRegisteredUntilStopped(t *testing.T) {
	agent := &agentAPI{services: map[string]agentService{}}
	consul := httptest.NewServer(agent)
	defer consul.Close()
	port := freePort(t)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var stdout syncBuffer
	done := make(chan int, 1)
	go func() {
		done <- run(ctx, nil, env(map[string]string{
			"CONSUL_HTTP_ADDR":   consul.URL,
			"CONSUL_HTTP_TOKEN":  "registrar-token-aaaa",
			"REGISTRAR_SERVICES": "localhost:8081/healthz", // el resolvedor real: localhost → 127.0.0.1
			"REGISTRAR_INTERVAL": "100ms",
			"REGISTRAR_PORT":     strconv.Itoa(port),
		}), &stdout, io.Discard)
	}()

	eventually(t, "registro de la instancia", func() bool { return agent.has("localhost-127.0.0.1") })
	eventually(t, "healthcheck del contenedor", func() bool { code, _ := healthcheck(port); return code == 0 })

	cancel()
	select {
	case code := <-done:
		if code != 0 {
			t.Fatalf("exit = %d", code)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("run no terminó al cancelar el contexto")
	}
	if !agent.has("localhost-127.0.0.1") {
		t.Fatal("al detenerse no da de baja: las instancias siguen corriendo y Consul las sigue chequeando")
	}
	logs := stdout.String()
	for _, want := range []string{`"message":"registrar_started"`, `"message":"instance_registered"`, `"message":"registrar_stopped"`} {
		if !strings.Contains(logs, want) {
			t.Fatalf("falta %s en el log:\n%s", want, logs)
		}
	}
}

func TestRunRejectsAnInvalidConfiguration(t *testing.T) {
	var stdout bytes.Buffer
	code := run(context.Background(), nil, env(map[string]string{"REGISTRAR_SERVICES": "web:5173"}), &stdout, io.Discard)
	if code != 1 || !strings.Contains(stdout.String(), `"level":"error"`) || !strings.Contains(stdout.String(), `"message":"invalid_configuration"`) ||
		!strings.Contains(stdout.String(), "CONSUL_HTTP_TOKEN") {
		t.Fatalf("code = %d, log = %s", code, stdout.String())
	}
}

func TestRunFailsWhenItsPortIsTaken(t *testing.T) {
	taken, err := net.Listen("tcp", ":0")
	if err != nil {
		t.Fatal(err)
	}
	defer taken.Close()
	values := validEnv()
	values["REGISTRAR_PORT"] = strconv.Itoa(taken.Addr().(*net.TCPAddr).Port)

	var stdout bytes.Buffer
	if code := run(context.Background(), nil, env(values), &stdout, io.Discard); code != 1 || !strings.Contains(stdout.String(), "listen_failed") {
		t.Fatalf("code = %d, log = %s", code, stdout.String())
	}
}

func TestRunFlags(t *testing.T) {
	if code := run(context.Background(), []string{"-nope"}, env(nil), io.Discard, io.Discard); code != 2 {
		t.Fatalf("una bandera desconocida sale con 2, no con %d", code)
	}
	if code := run(context.Background(), []string{"-h"}, env(nil), io.Discard, io.Discard); code != 0 {
		t.Fatalf("-h sale con 0, no con %d", code)
	}
}

func TestHealthcheckFlag(t *testing.T) {
	health := NewHealth(10 * time.Second)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server := &http.Server{Handler: health, ReadHeaderTimeout: time.Second}
	go func() { _ = server.Serve(listener) }()
	defer server.Close()
	port := listener.Addr().(*net.TCPAddr).Port

	if code, stderr := healthcheck(port); code != 1 || !strings.Contains(stderr, "503") {
		t.Fatalf("sin ninguna pasada completa no está sano: %d %q", code, stderr)
	}
	health.Record(0, errors.New("connection refused"))
	code, stdout, stderr := healthcheckOutput(port)
	if code != 0 {
		t.Fatalf("code = %d %q", code, stderr)
	}
	// El smoke de observabilidad lee el cuerpo de /healthz con `registrar -healthcheck`.
	if !strings.Contains(stdout, `"service":"registrar"`) || !strings.Contains(stdout, `"status":"ok"`) {
		t.Fatalf("stdout = %q", stdout)
	}
	if code, stderr := healthcheck(freePort(t)); code != 1 || !strings.Contains(stderr, "unhealthy") {
		t.Fatalf("sin nadie escuchando no está sano: %d %q", code, stderr)
	}
	code = run(context.Background(), []string{"-healthcheck"}, env(map[string]string{"REGISTRAR_PORT": "puerto"}), io.Discard, io.Discard)
	if code != 1 {
		t.Fatalf("un REGISTRAR_PORT inválido no está sano: %d", code)
	}
}

func TestReportLogsChangesAndTransitionsOnly(t *testing.T) {
	var out bytes.Buffer
	logger := newLogger(&out, "info")
	health := NewHealth(10 * time.Second)
	var state passState
	t0 := time.Unix(1000, 0)
	count := func(msg string) int { return strings.Count(out.String(), `"message":"`+msg+`"`) }

	state.report(Result{Registered: []string{"web-172.20.0.9"}, Deregistered: []string{"web-172.20.0.8"}, Instances: 1}, nil, t0, health, logger)
	if count("instance_registered") != 1 || count("instance_deregistered") != 1 {
		t.Fatalf("log = %s", out.String())
	}

	state.report(Result{Skipped: []string{"web"}}, nil, t0, health, logger)
	state.report(Result{Skipped: []string{"web"}}, nil, t0, health, logger)
	if count("dns_lookup_failed") != 1 {
		t.Fatalf("el mismo fallo de DNS se avisa una vez: %s", out.String())
	}

	boom := errors.New("connection refused")
	state.report(Result{}, boom, t0, health, logger)
	state.report(Result{}, boom, t0.Add(time.Second), health, logger)
	if count("consul_update_failed") != 1 {
		t.Fatalf("un error que persiste no se repite enseguida: %s", out.String())
	}
	state.report(Result{}, boom, t0.Add(warnEvery+time.Second), health, logger)
	if count("consul_update_failed") != 2 {
		t.Fatalf("tras warnEvery se vuelve a avisar: %s", out.String())
	}

	state.report(Result{Instances: 2}, nil, t0.Add(warnEvery+2*time.Second), health, logger)
	if count("consul_in_sync") != 1 {
		t.Fatalf("la recuperación se avisa: %s", out.String())
	}
}
