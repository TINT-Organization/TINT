// Package consul is a Caddy upstream source that takes the instances of a service from the
// Consul registry: only the ones whose health checks pass (ADR 0036, TINT R2 Service Discovery).
//
//	reverse_proxy identity-api:8081 {
//	    dynamic consul identity-api {
//	        address   http://consul:8500
//	        token     {env.CONSUL_HTTP_TOKEN}
//	        wait      10s
//	        max_stale 30s
//	        retry     1s
//	    }
//	}
//
// A background watcher follows Consul with blocking queries, so GetUpstreams never waits on the
// network and a change in the registry reaches Caddy as soon as Consul sees it, without reloading
// the configuration (a reload would close every proxied WebSocket). Handlers of the same service
// share one watcher, which survives config reloads.
//
// GetUpstreams fails, and Caddy falls back to the static upstreams of the handler (the Docker DNS
// name, i.e. the behavior before the registry existed), when Consul has not answered yet, when its
// last answer is older than max_stale, or when no instance passes its checks.
package consul

import (
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/caddyserver/caddy/v2"
	"github.com/caddyserver/caddy/v2/caddyconfig/caddyfile"
	"github.com/caddyserver/caddy/v2/modules/caddyhttp/reverseproxy"
)

const (
	defaultAddress  = "http://consul:8500"
	defaultWait     = 10 * time.Second
	defaultMaxStale = 30 * time.Second
	defaultRetry    = time.Second
)

func init() {
	caddy.RegisterModule(Upstreams{})
}

// Upstreams provides the healthy instances of a service registered in Consul.
type Upstreams struct {
	// Name of the service in the registry.
	Service string `json:"service,omitempty"`

	// Base URL of the Consul HTTP API. Default: {env.CONSUL_HTTP_ADDR}, or http://consul:8500.
	Address string `json:"address,omitempty"`

	// ACL token with service:read on Service and node:read. Default: {env.CONSUL_HTTP_TOKEN}.
	// Keep it as a placeholder so the secret is not written into the adapted JSON config.
	Token string `json:"token,omitempty"`

	// Longest time a blocking query waits for a change. Default: 10s.
	Wait caddy.Duration `json:"wait,omitempty"`

	// How long the last healthy list is trusted without a new answer from Consul. Must be
	// greater than Wait. Default: 30s.
	MaxStale caddy.Duration `json:"max_stale,omitempty"`

	// Pause before asking again after a failed request. Default: 1s.
	Retry caddy.Duration `json:"retry,omitempty"`

	key     string
	watcher *watcher
}

// CaddyModule returns the Caddy module information.
func (Upstreams) CaddyModule() caddy.ModuleInfo {
	return caddy.ModuleInfo{
		ID:  "http.reverse_proxy.upstreams.consul",
		New: func() caddy.Module { return new(Upstreams) },
	}
}

// Provision resolves the configuration and attaches the module to the shared watcher of its
// service, starting it if this is the first handler that needs it. It never contacts Consul, so a
// registry that is down does not stop Caddy from loading its config.
func (u *Upstreams) Provision(_ caddy.Context) error {
	cfg, err := u.config(caddy.NewReplacer())
	if err != nil {
		return err
	}
	value, _, err := watchers.LoadOrNew(cfg.key(), func() (caddy.Destructor, error) {
		w := newWatcher(cfg, caddy.Log().Named("http.reverse_proxy.upstreams.consul"))
		w.start()
		return w, nil
	})
	if err != nil {
		return err
	}
	u.key, u.watcher = cfg.key(), value.(*watcher)
	return nil
}

// Cleanup releases the watcher; the last handler that releases it stops it.
func (u *Upstreams) Cleanup() error {
	if u.key == "" {
		return nil
	}
	_, err := watchers.Delete(u.key)
	return err
}

// GetUpstreams returns the instances that pass their checks, from memory.
func (u *Upstreams) GetUpstreams(_ *http.Request) ([]*reverseproxy.Upstream, error) {
	addrs, err := u.watcher.healthy()
	if err != nil {
		return nil, err
	}
	upstreams := make([]*reverseproxy.Upstream, len(addrs))
	for i, addr := range addrs {
		upstreams[i] = &reverseproxy.Upstream{Dial: addr}
	}
	return upstreams, nil
}

// UnmarshalCaddyfile sets up the module from Caddyfile tokens:
//
//	dynamic consul <service> {
//	    address   <url>
//	    token     <token>
//	    wait      <duration>
//	    max_stale <duration>
//	    retry     <duration>
//	}
func (u *Upstreams) UnmarshalCaddyfile(d *caddyfile.Dispenser) error {
	d.Next() // the name of the upstream source ("consul")
	if !d.NextArg() {
		return d.ArgErr()
	}
	u.Service = d.Val()
	if d.NextArg() {
		return d.ArgErr()
	}

	for d.NextBlock(0) {
		option := d.Val()
		switch option {
		case "address", "token":
			value, err := singleArg(d)
			if err != nil {
				return err
			}
			if option == "address" {
				u.Address = value
			} else {
				u.Token = value
			}
		case "wait", "max_stale", "retry":
			value, err := singleArg(d)
			if err != nil {
				return err
			}
			dur, err := caddy.ParseDuration(value)
			if err != nil || dur <= 0 {
				return d.Errf("consul %s: '%s' is not a positive duration", option, value)
			}
			switch option {
			case "wait":
				u.Wait = caddy.Duration(dur)
			case "max_stale":
				u.MaxStale = caddy.Duration(dur)
			default:
				u.Retry = caddy.Duration(dur)
			}
		default:
			return d.Errf("unrecognized consul option '%s'", option)
		}
	}
	return nil
}

func singleArg(d *caddyfile.Dispenser) (string, error) {
	if !d.NextArg() {
		return "", d.ArgErr()
	}
	value := d.Val()
	if d.NextArg() {
		return "", d.ArgErr()
	}
	return value, nil
}

// watchConfig is the resolved configuration of a watcher; equal configs share a watcher.
type watchConfig struct {
	endpoint string
	service  string
	token    string
	wait     time.Duration
	maxStale time.Duration
	retry    time.Duration
}

func (c watchConfig) key() string {
	return strings.Join([]string{c.endpoint, c.token, c.wait.String(), c.maxStale.String(), c.retry.String()}, "|")
}

func (u Upstreams) config(repl *caddy.Replacer) (watchConfig, error) {
	service := strings.TrimSpace(repl.ReplaceAll(u.Service, ""))
	if service == "" {
		return watchConfig{}, errors.New("consul: the service name is required")
	}

	address := strings.TrimRight(strings.TrimSpace(repl.ReplaceAll(orEnv(u.Address, "CONSUL_HTTP_ADDR"), "")), "/")
	if address == "" {
		address = defaultAddress
	}
	base, err := url.Parse(address)
	if err != nil || (base.Scheme != "http" && base.Scheme != "https") || base.Host == "" {
		return watchConfig{}, fmt.Errorf("consul: address %q must be an http(s) URL", address)
	}

	cfg := watchConfig{
		endpoint: base.JoinPath("v1", "health", "service", url.PathEscape(service)).String(),
		service:  service,
		token:    strings.TrimSpace(repl.ReplaceAll(orEnv(u.Token, "CONSUL_HTTP_TOKEN"), "")),
		wait:     orDefault(u.Wait, defaultWait),
		maxStale: orDefault(u.MaxStale, defaultMaxStale),
		retry:    orDefault(u.Retry, defaultRetry),
	}
	if cfg.maxStale <= cfg.wait {
		return watchConfig{}, fmt.Errorf("consul: max_stale (%s) must be greater than wait (%s)", cfg.maxStale, cfg.wait)
	}
	return cfg, nil
}

func orEnv(value, variable string) string {
	if value == "" {
		return "{env." + variable + "}"
	}
	return value
}

func orDefault(value caddy.Duration, fallback time.Duration) time.Duration {
	if value <= 0 {
		return fallback
	}
	return time.Duration(value)
}

// Interface guards.
var (
	_ caddy.Provisioner           = (*Upstreams)(nil)
	_ caddy.CleanerUpper          = (*Upstreams)(nil)
	_ caddyfile.Unmarshaler       = (*Upstreams)(nil)
	_ reverseproxy.UpstreamSource = (*Upstreams)(nil)
)
