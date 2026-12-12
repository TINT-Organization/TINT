// Command registrar is TINT's third-party registrar (ADR 0036, R2 Service Discovery): it watches
// which containers of each service are running (Docker's embedded DNS) and keeps their instances
// registered in Consul, each with an HTTP health check run by Consul.
package main

import (
	"context"
	"os"
	"os/signal"
	"syscall"
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	code := run(ctx, os.Args[1:], os.Getenv, os.Stdout, os.Stderr)
	stop()
	os.Exit(code)
}
