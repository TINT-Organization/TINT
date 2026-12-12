package consul

import (
	"encoding/json"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/caddyserver/caddy/v2"
	"github.com/caddyserver/caddy/v2/caddyconfig"
	"github.com/caddyserver/caddy/v2/caddyconfig/caddyfile"
	_ "github.com/caddyserver/caddy/v2/caddyconfig/httpcaddyfile"
	"github.com/caddyserver/caddy/v2/modules/caddyhttp/reverseproxy"
)

func TestModuleIsAReverseProxyUpstreamSource(t *testing.T) {
	info := Upstreams{}.CaddyModule()
	if info.ID != "http.reverse_proxy.upstreams.consul" {
		t.Fatalf("ID = %s", info.ID)
	}
	if _, ok := info.New().(reverseproxy.UpstreamSource); !ok {
		t.Fatal("el módulo debe implementar reverseproxy.UpstreamSource")
	}
}

func TestUnmarshalCaddyfile(t *testing.T) {
	d := caddyfile.NewTestDispenser(`consul identity-api {
		address   http://consul:8500
		token     {env.CONSUL_HTTP_TOKEN}
		wait      5s
		max_stale 20s
		retry     500ms
	}`)
	var u Upstreams
	if err := u.UnmarshalCaddyfile(d); err != nil {
		t.Fatal(err)
	}
	want := Upstreams{
		Service:  "identity-api",
		Address:  "http://consul:8500",
		Token:    "{env.CONSUL_HTTP_TOKEN}",
		Wait:     caddy.Duration(5 * time.Second),
		MaxStale: caddy.Duration(20 * time.Second),
		Retry:    caddy.Duration(500 * time.Millisecond),
	}
	if u != want {
		t.Fatalf("got %+v\nwant %+v", u, want)
	}
}

func TestUnmarshalCaddyfileErrors(t *testing.T) {
	cases := map[string]string{
		"sin servicio":         `consul`,
		"dos servicios":        `consul a b`,
		"opción desconocida":   "consul a {\n\tdatacenter dc1\n}",
		"address sin valor":    "consul a {\n\taddress\n}",
		"address con dos":      "consul a {\n\taddress http://a http://b\n}",
		"token sin valor":      "consul a {\n\ttoken\n}",
		"duración inválida":    "consul a {\n\twait pronto\n}",
		"duración sin valor":   "consul a {\n\tmax_stale\n}",
		"duración con dos":     "consul a {\n\tretry 1s 2s\n}",
		"duración no positiva": "consul a {\n\twait 0s\n}",
	}
	for name, input := range cases {
		t.Run(name, func(t *testing.T) {
			var u Upstreams
			if err := u.UnmarshalCaddyfile(caddyfile.NewTestDispenser(input)); err == nil {
				t.Fatalf("debía fallar: %q -> %+v", input, u)
			}
		})
	}
}

func TestConfigDefaultsComeFromTheConsulEnvironment(t *testing.T) {
	t.Setenv("CONSUL_HTTP_ADDR", "http://registry:8500/")
	t.Setenv("CONSUL_HTTP_TOKEN", "gateway-token-aaaa")

	cfg, err := Upstreams{Service: "sync-core"}.config(caddy.NewReplacer())
	if err != nil {
		t.Fatal(err)
	}
	if cfg.endpoint != "http://registry:8500/v1/health/service/sync-core" {
		t.Fatalf("endpoint = %s", cfg.endpoint)
	}
	if cfg.token != "gateway-token-aaaa" || cfg.wait != defaultWait || cfg.maxStale != defaultMaxStale || cfg.retry != defaultRetry {
		t.Fatalf("cfg = %+v", cfg)
	}
}

func TestConfigFallsBackToTheComposeAddress(t *testing.T) {
	t.Setenv("CONSUL_HTTP_ADDR", "")
	t.Setenv("CONSUL_HTTP_TOKEN", "")

	cfg, err := Upstreams{Service: "web"}.config(caddy.NewReplacer())
	if err != nil {
		t.Fatal(err)
	}
	if cfg.endpoint != "http://consul:8500/v1/health/service/web" || cfg.token != "" {
		t.Fatalf("cfg = %+v", cfg)
	}
}

func TestConfigRejectsInvalidSettings(t *testing.T) {
	cases := map[string]Upstreams{
		"sin servicio":           {},
		"esquema no http":        {Service: "web", Address: "consul:8500"},
		"url sin host":           {Service: "web", Address: "http://"},
		"max_stale menor a wait": {Service: "web", Address: "http://consul:8500", Wait: caddy.Duration(time.Minute)},
	}
	for name, u := range cases {
		t.Run(name, func(t *testing.T) {
			if _, err := u.config(caddy.NewReplacer()); err == nil {
				t.Fatalf("debía fallar: %+v", u)
			}
		})
	}
}

func TestHandlersOfTheSameServiceShareOneWatcher(t *testing.T) {
	server := httptest.NewServer(newFakeConsul(instance("172.20.0.5", "", 8081)))
	defer server.Close()
	config := Upstreams{Service: "identity-api", Address: server.URL, Token: "t", Retry: caddy.Duration(10 * time.Millisecond)}

	first, second := config, config
	for _, u := range []*Upstreams{&first, &second} {
		if err := u.Provision(caddy.Context{}); err != nil {
			t.Fatal(err)
		}
	}
	if first.watcher != second.watcher {
		t.Fatal("forward_auth y reverse_proxy del mismo servicio deben compartir el watcher")
	}

	eventually(t, "upstreams", func() bool {
		ups, err := first.GetUpstreams(nil)
		return err == nil && len(ups) == 1 && ups[0].Dial == "172.20.0.5:8081"
	})
	again, _ := first.GetUpstreams(nil)
	ups, _ := first.GetUpstreams(nil)
	if again[0] == ups[0] {
		t.Fatal("cada llamada devuelve Upstream nuevos (Caddy los aprovisiona y los suelta por iteración)")
	}

	if err := first.Cleanup(); err != nil {
		t.Fatal(err)
	}
	select {
	case <-second.watcher.done:
		t.Fatal("el watcher sigue vivo mientras otro handler lo use")
	default:
	}
	if err := second.Cleanup(); err != nil {
		t.Fatal(err)
	}
	select {
	case <-second.watcher.done:
	case <-time.After(time.Second):
		t.Fatal("al soltar el último handler el watcher se detiene")
	}
}

func TestGetUpstreamsReturnsTheWatcherError(t *testing.T) {
	server := httptest.NewServer(newFakeConsul())
	server.Close()
	u := Upstreams{Service: "analytics", Address: server.URL, Token: "t"}
	if err := u.Provision(caddy.Context{}); err != nil {
		t.Fatal(err)
	}
	defer func() { _ = u.Cleanup() }()

	_, err := u.GetUpstreams(nil)
	if err == nil || !strings.Contains(err.Error(), "analytics") {
		t.Fatalf("el error nombra el servicio para el log de Caddy: %v", err)
	}
}

func TestProvisionRejectsAnInvalidConfig(t *testing.T) {
	u := Upstreams{}
	if err := u.Provision(caddy.Context{}); err == nil {
		t.Fatal("sin servicio no se aprovisiona")
	}
	if err := u.Cleanup(); err != nil {
		t.Fatalf("limpiar un módulo sin aprovisionar no falla: %v", err)
	}
}

func TestCaddyfileAdaptsDynamicConsul(t *testing.T) {
	adapter := caddyconfig.GetAdapter("caddyfile")
	out, warnings, err := adapter.Adapt([]byte(`http://:8080 {
	reverse_proxy identity-api:8081 {
		dynamic consul identity-api {
			address http://consul:8500
			token {env.CONSUL_HTTP_TOKEN}
		}
	}
}
`), nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(warnings) > 0 {
		t.Fatalf("warnings: %v", warnings)
	}
	var cfg struct {
		Apps struct {
			HTTP struct {
				Servers map[string]struct {
					Routes []struct {
						Handle []struct {
							Upstreams        []map[string]any `json:"upstreams"`
							DynamicUpstreams map[string]any   `json:"dynamic_upstreams"`
						} `json:"handle"`
					} `json:"routes"`
				} `json:"servers"`
			} `json:"http"`
		} `json:"apps"`
	}
	if err := json.Unmarshal(out, &cfg); err != nil {
		t.Fatal(err)
	}
	for _, server := range cfg.Apps.HTTP.Servers {
		handler := server.Routes[0].Handle[0]
		if handler.DynamicUpstreams["source"] != "consul" || handler.DynamicUpstreams["service"] != "identity-api" {
			t.Fatalf("dynamic_upstreams = %v", handler.DynamicUpstreams)
		}
		if handler.DynamicUpstreams["token"] != "{env.CONSUL_HTTP_TOKEN}" {
			t.Fatal("el token queda como placeholder: no se escribe en la configuración adaptada")
		}
		if len(handler.Upstreams) != 1 || handler.Upstreams[0]["dial"] != "identity-api:8081" {
			t.Fatalf("la dirección estática queda de respaldo: %v", handler.Upstreams)
		}
		return
	}
	t.Fatal("no hay servidores en la configuración adaptada")
}
