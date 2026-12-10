package main

import (
	"context"
	"errors"
	"fmt"
	"net"
	"sort"
	"strconv"
	"sync"
	"time"
)

const (
	// ownerKey/ownerValue mark the registrations this registrar owns; it never touches others.
	ownerKey   = "registered_by"
	ownerValue = "tint-registrar"
	// specKey records the port and health path, so a configuration change re-registers.
	specKey = "spec"
	// dnsTimeout bounds each lookup in Docker's embedded DNS. It answers the name of a running
	// service in milliseconds; the name of a service without containers goes to the host's DNS,
	// which may take seconds (measured: 0.5 s to over 2 s). A timeout only skips that service for
	// one pass, so a short bound is safe and keeps the pass close to its 1 s interval.
	dnsTimeout = time.Second
)

// Resolver is the deployment environment as the registrar sees it: Docker's embedded DNS
// resolves a Compose service name to the IP of each running container of that service.
type Resolver interface {
	LookupHost(ctx context.Context, host string) ([]string, error)
}

// Registry is the part of the Consul agent API the registrar uses.
type Registry interface {
	Owned(ctx context.Context) (map[string]agentService, error)
	Register(ctx context.Context, reg registration) error
	Deregister(ctx context.Context, id string) error
}

// Registrar keeps Consul in step with the running containers (third-party registration).
type Registrar struct {
	cfg      Config
	resolver Resolver
	registry Registry

	// refreshed lists the services whose instances were all registered again by this process.
	// Until a service is in it, its instances are registered again even if unchanged: the Consul
	// agent syncs each registration to the catalog with the token that made it, so registrations
	// left by a rotated (deleted) token stop syncing their health (measured: the catalog kept a
	// dead instance as passing). Registering again keeps the status of the check, so it is
	// harmless. It is per service: a service whose name does not resolve must not keep the others
	// rewriting every pass (measured with a reduced stack).
	refreshed map[string]bool
}

// Result says what one reconciliation changed.
type Result struct {
	Registered   []string // instance IDs added (or updated)
	Deregistered []string // instance IDs removed
	Skipped      []string // services whose DNS lookup failed: their registrations were left alone
	Instances    int      // instances running after this pass
}

// Reconcile compares the running instances of every managed service with the registrations this
// registrar owns, registers the new ones and deregisters the gone ones. The error covers only
// Consul failures; a failed DNS lookup skips that service (better a stale entry, which Consul's
// health check still guards, than dropping healthy instances).
func (r *Registrar) Reconcile(ctx context.Context) (Result, error) {
	owned, err := r.registry.Owned(ctx)
	if err != nil {
		return Result{}, fmt.Errorf("listing registrations: %w", err)
	}
	ids := make([]string, 0, len(owned))
	for id := range owned {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	if r.refreshed == nil {
		r.refreshed = make(map[string]bool, len(r.cfg.Services))
	}
	var result Result
	var errs []error
	managed := make(map[string]bool, len(r.cfg.Services))
	lookups := r.lookupAll(ctx)

	for i, spec := range r.cfg.Services {
		managed[spec.Name] = true
		if lookups[i].err != nil {
			result.Skipped = append(result.Skipped, spec.Name)
			continue
		}
		result.Instances += len(lookups[i].ips)
		failed := len(errs)
		desired := make(map[string]bool, len(lookups[i].ips))
		for _, ip := range lookups[i].ips {
			reg := r.registration(spec, ip)
			desired[reg.ID] = true
			if current, ok := owned[reg.ID]; r.refreshed[spec.Name] && ok && current.Address == reg.Address &&
				current.Port == reg.Port && current.Meta[specKey] == reg.Meta[specKey] {
				continue // unchanged: nothing to write
			}
			if err := r.registry.Register(ctx, reg); err != nil {
				errs = append(errs, err)
				continue
			}
			result.Registered = append(result.Registered, reg.ID)
		}
		for _, id := range ids {
			if owned[id].Service == spec.Name && !desired[id] {
				if err := r.deregister(ctx, id, &result); err != nil {
					errs = append(errs, err)
				}
			}
		}
		if len(errs) == failed {
			r.refreshed[spec.Name] = true
		}
	}
	for _, id := range ids {
		if !managed[owned[id].Service] {
			errs = append(errs, r.deregister(ctx, id, &result))
		}
	}
	return result, errors.Join(errs...)
}

// lookup is the answer of Docker's DNS for one service.
type lookup struct {
	ips []string
	err error
}

// lookupAll resolves every service at once, so a slow name (a service without containers, which
// Docker forwards to the host's DNS) costs one dnsTimeout per pass instead of one per name: in
// series, six such names made each pass take about 12 s. The answers keep the order of the
// configuration, so the writes that follow stay sequential and deterministic.
func (r *Registrar) lookupAll(ctx context.Context) []lookup {
	out := make([]lookup, len(r.cfg.Services))
	var wg sync.WaitGroup
	for i, spec := range r.cfg.Services {
		wg.Add(1)
		go func(i int, name string) {
			defer wg.Done()
			ips, err := r.instances(ctx, name)
			out[i] = lookup{ips: ips, err: err}
		}(i, spec.Name)
	}
	wg.Wait()
	return out
}

func (r *Registrar) deregister(ctx context.Context, id string, result *Result) error {
	if err := r.registry.Deregister(ctx, id); err != nil {
		return err
	}
	result.Deregistered = append(result.Deregistered, id)
	return nil
}

// instances returns the IPv4 addresses of the running containers of a service, sorted. NXDOMAIN
// means no container is running.
func (r *Registrar) instances(ctx context.Context, name string) ([]string, error) {
	ctx, cancel := context.WithTimeout(ctx, dnsTimeout)
	defer cancel()
	addrs, err := r.resolver.LookupHost(ctx, name)
	if err != nil {
		var dnsErr *net.DNSError
		if errors.As(err, &dnsErr) && dnsErr.IsNotFound {
			return nil, nil
		}
		return nil, fmt.Errorf("resolving %s: %w", name, err)
	}
	seen := map[string]bool{}
	ips := make([]string, 0, len(addrs))
	for _, addr := range addrs {
		if ip := net.ParseIP(addr); ip != nil && ip.To4() != nil && !seen[addr] {
			seen[addr] = true
			ips = append(ips, addr)
		}
	}
	sort.Strings(ips)
	return ips, nil
}

func (r *Registrar) registration(spec ServiceSpec, ip string) registration {
	id := spec.Name + "-" + ip
	return registration{
		ID:      id,
		Name:    spec.Name,
		Address: ip,
		Port:    spec.Port,
		Tags:    []string{"tint"},
		Meta:    map[string]string{ownerKey: ownerValue, specKey: strconv.Itoa(spec.Port) + spec.HealthPath},
		Check: &check{
			Name:                           "GET " + spec.HealthPath,
			HTTP:                           "http://" + net.JoinHostPort(ip, strconv.Itoa(spec.Port)) + spec.HealthPath,
			Method:                         "GET",
			Interval:                       r.cfg.CheckInterval.String(),
			Timeout:                        r.cfg.CheckTimeout.String(),
			FailuresBeforeCritical:         r.cfg.CheckFailures,
			DeregisterCriticalServiceAfter: r.cfg.DeregisterAfter.String(),
		},
	}
}
