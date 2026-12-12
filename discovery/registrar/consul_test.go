package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestConsulClientListsOnlyTheRegistrationsItOwns(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != "/v1/agent/services" {
			t.Errorf("%s %s", r.Method, r.URL.Path)
		}
		if got := r.URL.Query().Get("filter"); got != `Meta.registered_by == "tint-registrar"` {
			t.Errorf("filter = %q", got)
		}
		if r.Header.Get("X-Consul-Token") != "registrar-token-aaaa" {
			t.Errorf("token = %q", r.Header.Get("X-Consul-Token"))
		}
		_, _ = io.WriteString(w, `{"web-172.20.0.9":{"ID":"web-172.20.0.9","Service":"web","Address":"172.20.0.9","Port":5173,"Meta":{"registered_by":"tint-registrar","spec":"5173/healthz"}}}`)
	}))
	defer server.Close()

	client := newTestClient(t, server.URL)
	owned, err := client.Owned(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	got := owned["web-172.20.0.9"]
	if got.Service != "web" || got.Address != "172.20.0.9" || got.Port != 5173 || got.Meta["spec"] != "5173/healthz" {
		t.Fatalf("owned = %+v", owned)
	}
}

func TestConsulClientRegistersWithAHealthCheck(t *testing.T) {
	var body registration
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPut || r.URL.Path != "/v1/agent/service/register" {
			t.Errorf("%s %s", r.Method, r.URL.Path)
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
	}))
	defer server.Close()

	reg := registration{ID: "web-172.20.0.9", Name: "web", Address: "172.20.0.9", Port: 5173,
		Check: &check{HTTP: "http://172.20.0.9:5173/healthz", Interval: "1s"}}
	if err := newTestClient(t, server.URL).Register(context.Background(), reg); err != nil {
		t.Fatal(err)
	}
	if body.ID != reg.ID || body.Check == nil || body.Check.HTTP != reg.Check.HTTP {
		t.Fatalf("body = %+v", body)
	}
}

func TestConsulClientDeregistersByEscapedID(t *testing.T) {
	var path string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPut {
			t.Errorf("method = %s", r.Method)
		}
		path = r.URL.EscapedPath()
	}))
	defer server.Close()

	if err := newTestClient(t, server.URL).Deregister(context.Background(), "web 172.20.0.9"); err != nil {
		t.Fatal(err)
	}
	if path != "/v1/agent/service/deregister/web%20172.20.0.9" {
		t.Fatalf("path = %s", path)
	}
}

func TestConsulClientReportsDeniedRequests(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		http.Error(w, "Permission denied: token lacks service:write on identity-api", http.StatusForbidden)
	}))
	defer server.Close()
	client := newTestClient(t, server.URL)

	err := client.Register(context.Background(), registration{ID: "x", Name: "identity-api"})
	if err == nil || !strings.Contains(err.Error(), "403") || !strings.Contains(err.Error(), "service:write") {
		t.Fatalf("err = %v", err)
	}
	if _, err := client.Owned(context.Background()); err == nil {
		t.Fatal("un 403 al listar es un error")
	}
}

func TestConsulClientRejectsAnUndecodableList(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = io.WriteString(w, "[]")
	}))
	defer server.Close()
	if _, err := newTestClient(t, server.URL).Owned(context.Background()); err == nil {
		t.Fatal("una lista que no es un objeto debe fallar")
	}
}

func TestConsulClientFailsWhenConsulIsDown(t *testing.T) {
	server := httptest.NewServer(http.NotFoundHandler())
	server.Close()
	if _, err := newTestClient(t, server.URL).Owned(context.Background()); err == nil {
		t.Fatal("sin Consul no hay lista")
	}
}

func newTestClient(t *testing.T, base string) *ConsulClient {
	t.Helper()
	client, err := NewConsulClient(base, "registrar-token-aaaa", time.Second)
	if err != nil {
		t.Fatal(err)
	}
	return client
}

func TestNewConsulClientValidatesTheAddress(t *testing.T) {
	if _, err := NewConsulClient("://bad", "t", time.Second); err == nil {
		t.Fatal("una URL inválida debe fallar")
	}
}
