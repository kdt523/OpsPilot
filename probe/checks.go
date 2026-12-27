package main

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"time"
)

const (
	dnsTimeout  = 2 * time.Second
	maxTimeout  = 5 * time.Second
	defaultTCP  = time.Second
	defaultHTTP = 2 * time.Second
)

// Resolver is the part of net.Resolver the probe needs; tests replace it.
type Resolver interface {
	LookupHost(ctx context.Context, host string) ([]string, error)
}

// Prober answers the check endpoints.
type Prober struct {
	allow    Allowlist
	resolver Resolver
	dial     func(ctx context.Context, network, address string) (net.Conn, error)
	metrics  *Metrics
	log      *slog.Logger
}

// NewProber uses the real network.
func NewProber(allow Allowlist, log *slog.Logger) *Prober {
	return &Prober{allow: allow, resolver: net.DefaultResolver, dial: (&net.Dialer{}).DialContext, metrics: NewMetrics(), log: log}
}

type result struct {
	OK         bool     `json:"ok"`
	Host       string   `json:"host,omitempty"`
	Port       int      `json:"port,omitempty"`
	URL        string   `json:"url,omitempty"`
	StatusCode int      `json:"status_code,omitempty"`
	IPs        []string `json:"resolved_ips,omitempty"`
	LatencyMS  int64    `json:"latency_ms"`
	Error      string   `json:"error,omitempty"`
}

func reply(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}

func refuse(w http.ResponseWriter, message string) {
	reply(w, http.StatusBadRequest, map[string]any{"ok": false, "error": message})
}

// finish records and sends the outcome. A failed check is still a successful request.
func (p *Prober) finish(w http.ResponseWriter, kind string, start time.Time, r result, err error) {
	elapsed := time.Since(start)
	r.LatencyMS = elapsed.Milliseconds()
	if err != nil {
		r.OK, r.Error = false, err.Error()
	}
	p.metrics.Observe(kind, r.OK, elapsed)
	p.log.Info("check", "kind", kind, "host", r.Host, "url", r.URL, "ok", r.OK, "latency_ms", r.LatencyMS, "error", r.Error)
	reply(w, http.StatusOK, r)
}

func timeout(q url.Values, fallback time.Duration) time.Duration {
	ms, err := strconv.Atoi(q.Get("timeout_ms"))
	if err != nil || ms <= 0 {
		return fallback
	}
	return min(time.Duration(ms)*time.Millisecond, maxTimeout)
}

// DNS handles GET /dns?host=
func (p *Prober) DNS(w http.ResponseWriter, r *http.Request) {
	host := r.URL.Query().Get("host")
	name, ok := p.allow.Resolve(host)
	if !ok {
		refuse(w, "host not allowed")
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), dnsTimeout)
	defer cancel()
	start := time.Now()
	ips, err := p.resolver.LookupHost(ctx, name)
	p.finish(w, "dns", start, result{OK: true, Host: host, IPs: ips}, err)
}

// TCP handles GET /tcp?host=&port=&timeout_ms=
func (p *Prober) TCP(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	host := q.Get("host")
	name, ok := p.allow.Resolve(host)
	if !ok {
		refuse(w, "host not allowed")
		return
	}
	port, err := strconv.Atoi(q.Get("port"))
	if err != nil || port < 1 || port > 65535 {
		refuse(w, "port must be between 1 and 65535")
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), timeout(q, defaultTCP))
	defer cancel()
	start := time.Now()
	conn, err := p.dial(ctx, "tcp", net.JoinHostPort(name, strconv.Itoa(port)))
	if err == nil {
		_ = conn.Close()
	}
	p.finish(w, "tcp", start, result{OK: true, Host: host, Port: port}, err)
}

// HTTP handles GET /http?url=&timeout_ms=
func (p *Prober) HTTP(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	target, err := url.Parse(q.Get("url"))
	if err != nil || target.Scheme != "http" || target.User != nil {
		refuse(w, "url must be a plain http:// URL")
		return
	}
	name, ok := p.allow.Resolve(target.Hostname())
	if !ok {
		refuse(w, "host not allowed")
		return
	}
	client := &http.Client{
		Timeout: timeout(q, defaultHTTP),
		// Connect to the name the allowlist approved, whatever the URL or a proxy variable says.
		Transport: &http.Transport{DisableKeepAlives: true, DialContext: func(ctx context.Context, network, address string) (net.Conn, error) {
			_, port, err := net.SplitHostPort(address)
			if err != nil {
				return nil, err
			}
			return p.dial(ctx, network, net.JoinHostPort(name, port))
		}},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	start := time.Now()
	out := result{URL: target.String()}
	req, err := http.NewRequestWithContext(r.Context(), http.MethodGet, target.String(), nil)
	if err == nil {
		var resp *http.Response
		if resp, err = client.Do(req); err == nil {
			_, _ = io.CopyN(io.Discard, resp.Body, 1024)
			_ = resp.Body.Close()
			out.StatusCode, out.OK = resp.StatusCode, resp.StatusCode < 500
		}
	}
	p.finish(w, "http", start, out, err)
}
