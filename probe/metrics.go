package main

import (
	"fmt"
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"
)

var buckets = []float64{0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5}

type histogram struct {
	counts []uint64 // cumulative, one per bucket
	sum    float64
	total  uint64
}

type checkKey struct {
	kind string
	ok   bool
}

// Metrics is a two-metric Prometheus exporter. The official client library would be the only
// dependency of this binary, for output that fits in one function.
type Metrics struct {
	mu        sync.Mutex
	checks    map[checkKey]uint64
	durations map[string]*histogram
}

// NewMetrics returns an empty registry.
func NewMetrics() *Metrics {
	return &Metrics{checks: map[checkKey]uint64{}, durations: map[string]*histogram{}}
}

// Observe counts one check.
func (m *Metrics) Observe(kind string, ok bool, elapsed time.Duration) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.checks[checkKey{kind, ok}]++
	h := m.durations[kind]
	if h == nil {
		h = &histogram{counts: make([]uint64, len(buckets))}
		m.durations[kind] = h
	}
	s := elapsed.Seconds()
	h.sum += s
	h.total++
	for i, le := range buckets {
		if s <= le {
			h.counts[i]++
		}
	}
}

// ServeHTTP writes the text exposition format.
func (m *Metrics) ServeHTTP(w http.ResponseWriter, _ *http.Request) {
	m.mu.Lock()
	defer m.mu.Unlock()
	var lines []string
	for k, n := range m.checks {
		lines = append(lines, fmt.Sprintf("probe_checks_total{kind=%q,ok=\"%t\"} %d", k.kind, k.ok, n))
	}
	sort.Strings(lines)
	var b strings.Builder
	b.WriteString("# HELP probe_checks_total Checks by kind and outcome.\n# TYPE probe_checks_total counter\n")
	for _, l := range lines {
		b.WriteString(l + "\n")
	}
	b.WriteString("# HELP probe_check_duration_seconds Check duration.\n# TYPE probe_check_duration_seconds histogram\n")
	kinds := make([]string, 0, len(m.durations))
	for kind := range m.durations {
		kinds = append(kinds, kind)
	}
	sort.Strings(kinds)
	for _, kind := range kinds {
		h := m.durations[kind]
		for i, le := range buckets {
			fmt.Fprintf(&b, "probe_check_duration_seconds_bucket{kind=%q,le=\"%g\"} %d\n", kind, le, h.counts[i])
		}
		fmt.Fprintf(&b, "probe_check_duration_seconds_bucket{kind=%q,le=\"+Inf\"} %d\n", kind, h.total)
		fmt.Fprintf(&b, "probe_check_duration_seconds_sum{kind=%q} %g\n", kind, h.sum)
		fmt.Fprintf(&b, "probe_check_duration_seconds_count{kind=%q} %d\n", kind, h.total)
	}
	w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
	_, _ = w.Write([]byte(b.String()))
}
