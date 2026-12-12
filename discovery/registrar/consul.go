package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// agentService is an entry of GET /v1/agent/services.
type agentService struct {
	ID      string            `json:"ID"`
	Service string            `json:"Service"`
	Address string            `json:"Address"`
	Port    int               `json:"Port"`
	Meta    map[string]string `json:"Meta"`
}

// registration is the body of PUT /v1/agent/service/register.
type registration struct {
	ID      string            `json:"ID"`
	Name    string            `json:"Name"`
	Address string            `json:"Address"`
	Port    int               `json:"Port"`
	Tags    []string          `json:"Tags,omitempty"`
	Meta    map[string]string `json:"Meta,omitempty"`
	Check   *check            `json:"Check,omitempty"`
}

// check is the HTTP health check Consul runs against each instance. It starts critical, so an
// instance gets no traffic until its first check passes.
type check struct {
	Name                           string `json:"Name,omitempty"`
	HTTP                           string `json:"HTTP"`
	Method                         string `json:"Method,omitempty"`
	Interval                       string `json:"Interval"`
	Timeout                        string `json:"Timeout,omitempty"`
	FailuresBeforeCritical         int    `json:"FailuresBeforeCritical,omitempty"`
	DeregisterCriticalServiceAfter string `json:"DeregisterCriticalServiceAfter,omitempty"`
}

// ConsulClient talks to the local Consul agent's HTTP API with the registrar's token.
type ConsulClient struct {
	base  *url.URL
	token string
	http  *http.Client
}

// NewConsulClient builds a client for the agent at base.
func NewConsulClient(base, token string, timeout time.Duration) (*ConsulClient, error) {
	u, err := url.Parse(base)
	if err != nil {
		return nil, fmt.Errorf("consul address: %w", err)
	}
	return &ConsulClient{base: u, token: token, http: &http.Client{Timeout: timeout}}, nil
}

// Owned lists the registrations made by this registrar (marked with Meta.registered_by).
func (c *ConsulClient) Owned(ctx context.Context) (map[string]agentService, error) {
	query := url.Values{"filter": {fmt.Sprintf("Meta.%s == %q", ownerKey, ownerValue)}}
	var out map[string]agentService
	if err := c.do(ctx, http.MethodGet, "/v1/agent/services", query, nil, &out); err != nil {
		return nil, err
	}
	return out, nil
}

// Register adds or replaces an instance and its health check.
func (c *ConsulClient) Register(ctx context.Context, reg registration) error {
	return c.do(ctx, http.MethodPut, "/v1/agent/service/register", nil, reg, nil)
}

// Deregister removes an instance (and its check).
func (c *ConsulClient) Deregister(ctx context.Context, id string) error {
	return c.do(ctx, http.MethodPut, "/v1/agent/service/deregister/"+url.PathEscape(id), nil, nil, nil)
}

func (c *ConsulClient) do(ctx context.Context, method, path string, query url.Values, in, out any) error {
	target := c.base.JoinPath(path) // path is already escaped (see Deregister)
	target.RawQuery = query.Encode()

	var body io.Reader
	if in != nil {
		payload, err := json.Marshal(in)
		if err != nil {
			return err
		}
		body = bytes.NewReader(payload)
	}
	req, err := http.NewRequestWithContext(ctx, method, target.String(), body)
	if err != nil {
		return err
	}
	req.Header.Set("X-Consul-Token", c.token)
	if in != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		text, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
		return fmt.Errorf("consul %s %s: %d %s", method, path, resp.StatusCode, strings.TrimSpace(string(text)))
	}
	if out == nil {
		return nil
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 4<<20)).Decode(out); err != nil {
		return fmt.Errorf("consul %s %s: %w", method, path, err)
	}
	return nil
}
