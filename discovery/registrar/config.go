package main

import (
	"errors"
	"fmt"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// ServiceSpec is a service to keep registered: its Docker DNS name (also its name in Consul), the
// port its instances listen on and the path of their health check.
type ServiceSpec struct {
	Name       string
	Port       int
	HealthPath string
}

func (s ServiceSpec) String() string { return fmt.Sprintf("%s:%d%s", s.Name, s.Port, s.HealthPath) }

// Config comes from the environment (docker-compose.yml).
type Config struct {
	ConsulAddr      string        // CONSUL_HTTP_ADDR (http://consul:8500)
	Token           string        // CONSUL_HTTP_TOKEN: service:write on the managed services only
	Services        []ServiceSpec // REGISTRAR_SERVICES: "name:port/path ..."
	Interval        time.Duration // REGISTRAR_INTERVAL (1s): how often the DNS is compared with Consul
	CheckInterval   time.Duration // REGISTRAR_CHECK_INTERVAL (1s, Consul's minimum)
	CheckTimeout    time.Duration // REGISTRAR_CHECK_TIMEOUT (1s)
	CheckFailures   int           // REGISTRAR_CHECK_FAILURES (2): failed checks in a row before critical
	DeregisterAfter time.Duration // REGISTRAR_DEREGISTER_AFTER (1m, Consul's minimum): reaping by Consul
	Port            int           // REGISTRAR_PORT (8090): /healthz
	LogLevel        string        // LOG_LEVEL (info)
}

var dnsLabel = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)

// LoadConfig reads and validates the configuration.
func LoadConfig(getenv func(string) string) (Config, error) {
	cfg := Config{
		ConsulAddr: strings.TrimRight(valueOr(getenv("CONSUL_HTTP_ADDR"), "http://consul:8500"), "/"),
		Token:      strings.TrimSpace(getenv("CONSUL_HTTP_TOKEN")),
		LogLevel:   strings.ToLower(valueOr(getenv("LOG_LEVEL"), "info")),
	}
	var errs []error
	if cfg.Token == "" {
		errs = append(errs, errors.New("CONSUL_HTTP_TOKEN is required (the registrar's ACL token)"))
	}
	if u, err := url.Parse(cfg.ConsulAddr); err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		errs = append(errs, fmt.Errorf("CONSUL_HTTP_ADDR %q must be an http(s) URL", cfg.ConsulAddr))
	}
	services, err := ParseServices(getenv("REGISTRAR_SERVICES"))
	if err != nil {
		errs = append(errs, fmt.Errorf("REGISTRAR_SERVICES: %w", err))
	}
	cfg.Services = services

	durations := []struct {
		target   *time.Duration
		variable string
		fallback time.Duration
		minimum  time.Duration
	}{
		{&cfg.Interval, "REGISTRAR_INTERVAL", time.Second, 100 * time.Millisecond},
		{&cfg.CheckInterval, "REGISTRAR_CHECK_INTERVAL", time.Second, time.Second},
		{&cfg.CheckTimeout, "REGISTRAR_CHECK_TIMEOUT", time.Second, time.Millisecond},
		{&cfg.DeregisterAfter, "REGISTRAR_DEREGISTER_AFTER", time.Minute, time.Minute},
	}
	for _, d := range durations {
		value, err := duration(getenv(d.variable), d.fallback)
		if err == nil && value < d.minimum {
			err = fmt.Errorf("must be at least %s", d.minimum)
		}
		if err != nil {
			errs = append(errs, fmt.Errorf("%s: %w", d.variable, err))
		}
		*d.target = value
	}

	if cfg.CheckFailures, err = integer(getenv("REGISTRAR_CHECK_FAILURES"), 2, 1, 100); err != nil {
		errs = append(errs, fmt.Errorf("REGISTRAR_CHECK_FAILURES: %w", err))
	}
	if cfg.Port, err = integer(getenv("REGISTRAR_PORT"), 8090, 1, 65535); err != nil {
		errs = append(errs, fmt.Errorf("REGISTRAR_PORT: %w", err))
	}
	if _, ok := validLevels[cfg.LogLevel]; !ok {
		errs = append(errs, fmt.Errorf("LOG_LEVEL %q must be debug, info, warn or error", cfg.LogLevel))
	}
	return cfg, errors.Join(errs...)
}

// ParseServices reads "name:port[/path]" entries separated by spaces, commas or new lines. The
// path defaults to /healthz (ADR 0021).
func ParseServices(raw string) ([]ServiceSpec, error) {
	fields := strings.FieldsFunc(raw, func(r rune) bool { return r == ',' || r == ' ' || r == '\n' || r == '\t' })
	if len(fields) == 0 {
		return nil, errors.New("no services to register")
	}
	specs := make([]ServiceSpec, 0, len(fields))
	seen := map[string]bool{}
	for _, field := range fields {
		name, rest, ok := strings.Cut(field, ":")
		if !ok {
			return nil, fmt.Errorf("%q: expected name:port[/path]", field)
		}
		if !dnsLabel.MatchString(name) {
			return nil, fmt.Errorf("%q: %q is not a Docker DNS name", field, name)
		}
		if seen[name] {
			return nil, fmt.Errorf("%q is listed twice", name)
		}
		seen[name] = true
		portText, path, hasPath := strings.Cut(rest, "/")
		port, err := strconv.Atoi(portText)
		if err != nil || port < 1 || port > 65535 {
			return nil, fmt.Errorf("%q: invalid port %q", field, portText)
		}
		healthPath := "/healthz"
		if hasPath {
			healthPath = "/" + path
		}
		specs = append(specs, ServiceSpec{Name: name, Port: port, HealthPath: healthPath})
	}
	return specs, nil
}

func valueOr(value, fallback string) string {
	if strings.TrimSpace(value) == "" {
		return fallback
	}
	return strings.TrimSpace(value)
}

func duration(raw string, fallback time.Duration) (time.Duration, error) {
	if strings.TrimSpace(raw) == "" {
		return fallback, nil
	}
	value, err := time.ParseDuration(strings.TrimSpace(raw))
	if err != nil {
		return fallback, fmt.Errorf("%q is not a duration", raw)
	}
	return value, nil
}

func integer(raw string, fallback, minimum, maximum int) (int, error) {
	if strings.TrimSpace(raw) == "" {
		return fallback, nil
	}
	value, err := strconv.Atoi(strings.TrimSpace(raw))
	if err != nil || value < minimum || value > maximum {
		return fallback, fmt.Errorf("%q must be an integer between %d and %d", raw, minimum, maximum)
	}
	return value, nil
}
