package main

import (
	"context"
	"errors"
	"flag"
	"io"
	"log/slog"
	"net"
	"net/http"
	"slices"
	"strconv"
	"time"
)

const (
	// warnEvery spaces out the warnings while an error persists.
	warnEvery = 30 * time.Second
	// passTimeout bounds a reconciliation pass even if Consul hangs (each request times out at 5 s).
	passTimeout = 20 * time.Second
	// stalledAfter is how long /healthz waits for a pass before reporting the loop as stalled.
	stalledAfter = 30 * time.Second
)

// run is main without the process: it returns the exit code.
func run(ctx context.Context, args []string, getenv func(string) string, stdout, stderr io.Writer) int {
	flags := flag.NewFlagSet("registrar", flag.ContinueOnError)
	flags.SetOutput(stderr)
	healthcheck := flags.Bool("healthcheck", false, "check this registrar's /healthz and exit (container healthcheck)")
	if err := flags.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return 0
		}
		return 2
	}
	if *healthcheck {
		port, err := integer(getenv("REGISTRAR_PORT"), 8090, 1, 65535)
		var body string
		if err == nil {
			body, err = probe(&http.Client{Timeout: 2 * time.Second}, port)
		}
		if err != nil {
			_, _ = io.WriteString(stderr, "unhealthy: "+err.Error()+"\n")
			return 1
		}
		_, _ = io.WriteString(stdout, body)
		return 0
	}

	cfg, err := LoadConfig(getenv)
	logger := newLogger(stdout, cfg.LogLevel)
	if err != nil {
		logger.Error("invalid_configuration", "error", err)
		return 1
	}
	client, err := NewConsulClient(cfg.ConsulAddr, cfg.Token, 5*time.Second)
	if err != nil {
		logger.Error("invalid_configuration", "error", err)
		return 1
	}
	listener, err := net.Listen("tcp", ":"+strconv.Itoa(cfg.Port))
	if err != nil {
		logger.Error("listen_failed", "port", cfg.Port, "error", err)
		return 1
	}
	serve(ctx, cfg, &Registrar{cfg: cfg, resolver: net.DefaultResolver, registry: client}, logger, listener)
	return 0
}

// serve exposes /healthz on listener and reconciles every cfg.Interval until ctx ends. It never
// deregisters on exit: the instances keep running, and Consul keeps checking them meanwhile.
func serve(ctx context.Context, cfg Config, registrar *Registrar, logger *slog.Logger, listener net.Listener) {
	health := NewHealth(stalledAfter)
	mux := http.NewServeMux()
	mux.Handle("/healthz", health)
	server := &http.Server{Handler: mux, ReadHeaderTimeout: 5 * time.Second}
	go func() { _ = server.Serve(listener) }()

	names := make([]string, len(cfg.Services))
	for i, s := range cfg.Services {
		names[i] = s.String()
	}
	logger.Info("registrar_started", "consul", cfg.ConsulAddr, "services", names, "interval", cfg.Interval.String())

	ticker := time.NewTicker(cfg.Interval)
	defer ticker.Stop()
	var state passState
	for ctx.Err() == nil {
		passCtx, cancel := context.WithTimeout(ctx, passTimeout)
		result, err := registrar.Reconcile(passCtx)
		cancel()
		if ctx.Err() != nil {
			break
		}
		state.report(result, err, time.Now(), health, logger)
		select {
		case <-ctx.Done():
		case <-ticker.C:
		}
	}

	shutdown, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	_ = server.Shutdown(shutdown)
	logger.Info("registrar_stopped", "note", "its registrations stay in Consul")
}

// passState remembers what earlier passes reported, so only changes and transitions are logged.
type passState struct {
	failing  bool
	lastWarn time.Time
	skipped  []string
}

// report logs what a pass changed and records it in health.
func (s *passState) report(result Result, err error, now time.Time, health *Health, logger *slog.Logger) {
	health.Record(result.Instances, err)
	for _, id := range result.Registered {
		logger.Info("instance_registered", "id", id)
	}
	for _, id := range result.Deregistered {
		logger.Info("instance_deregistered", "id", id)
	}
	if len(result.Skipped) > 0 && !slices.Equal(s.skipped, result.Skipped) {
		logger.Warn("dns_lookup_failed", "services", result.Skipped, "note", "keeping the current registrations")
	}
	s.skipped = result.Skipped

	if err != nil {
		if !s.failing || now.Sub(s.lastWarn) >= warnEvery {
			logger.Warn("consul_update_failed", "error", err)
			s.lastWarn = now
		}
		s.failing = true
		return
	}
	if s.failing {
		logger.Info("consul_in_sync")
	}
	s.failing = false
}
