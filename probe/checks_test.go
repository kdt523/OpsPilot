package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"
)

func TestAllowlist(t *testing.T) {
	allow := NewAllowlist(" example.com, 10.9.9.9 ,")
	cases := []struct {
		host, want string
		ok         bool
	}{
		{"orders", "orders", true},
		{"orders.demo", "orders.demo.svc.cluster.local.", true},
		{"orders.demo.svc", "orders.demo.svc.cluster.local.", true},
		{"orders.demo.svc.cluster.local", "orders.demo.svc.cluster.local.", true},
		{"order.demo", "order.demo.svc.cluster.local.", true},
		// Not a known TLD, but it can only ever resolve inside the cluster.
		{"evil.xyz", "evil.xyz.svc.cluster.local.", true},
		{"example.com", "example.com", true},
		{"10.9.9.9", "10.9.9.9", true},
		{"google.com", "", false},
		{"metadata.google.internal", "", false},
		{"10.0.0.1", "", false},
		{"169.254.169.254", "", false},
		{"::1", "", false},
		{"orders..demo", "", false},
		{"Orders", "", false},
		{"-orders", "", false},
		{"orders.demo.svc.evil.com", "", false},
		{"orders/..", "", false},
		{strings.Repeat("a", 300), "", false},
		{"", "", false},
	}
	for _, c := range cases {
		if got, ok := allow.Resolve(c.host); got != c.want || ok != c.ok {
			t.Errorf("Resolve(%q) = %q, %v; want %q, %v", c.host, got, ok, c.want, c.ok)
		}
	}
}

type fakeResolver struct {
	ips []string
	err error
}

func (f fakeResolver) LookupHost(context.Context, string) ([]string, error) { return f.ips, f.err }

// testProber sends every connection to `address`, or fails with `dialErr`.
func testProber(address string, dialErr error) *Prober {
	p := NewProber(NewAllowlist(""), slog.New(slog.NewTextHandler(io.Discard, nil)))
	p.dial = func(ctx context.Context, network, _ string) (net.Conn, error) {
		if dialErr != nil {
			return nil, dialErr
		}
		return (&net.Dialer{}).DialContext(ctx, network, address)
	}
	return p
}

func get(t *testing.T, p *Prober, path string) (int, result) {
	t.Helper()
	rec := httptest.NewRecorder()
	newMux(p).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
	var r result
	if err := json.Unmarshal(rec.Body.Bytes(), &r); err != nil {
		t.Fatalf("%s: %v in %q", path, err, rec.Body)
	}
	return rec.Code, r
}

func TestDNS(t *testing.T) {
	p := testProber("", nil)
	p.resolver = fakeResolver{ips: []string{"10.43.0.7"}}
	if code, r := get(t, p, "/dns?host=orders.demo"); code != 200 || !r.OK || r.IPs[0] != "10.43.0.7" || r.Host != "orders.demo" {
		t.Errorf("got %d %+v", code, r)
	}
	p.resolver = fakeResolver{err: errors.New("no such host")}
	if code, r := get(t, p, "/dns?host=order.demo"); code != 200 || r.OK || r.Error != "no such host" {
		t.Errorf("got %d %+v", code, r)
	}
}

func TestTCP(t *testing.T) {
	srv := httptest.NewServer(http.NotFoundHandler())
	defer srv.Close()
	address := srv.Listener.Addr().String()
	if code, r := get(t, testProber(address, nil), "/tcp?host=redis-demo.demo&port=6379"); code != 200 || !r.OK || r.Port != 6379 {
		t.Errorf("got %d %+v", code, r)
	}
	refused := testProber("", errors.New("connection refused"))
	if code, r := get(t, refused, "/tcp?host=redis-demo&port=6379&timeout_ms=50"); code != 200 || r.OK || r.Error != "connection refused" {
		t.Errorf("got %d %+v", code, r)
	}
}

func TestHTTP(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/broken":
			w.WriteHeader(http.StatusServiceUnavailable)
		case "/moved":
			http.Redirect(w, r, "http://169.254.169.254/", http.StatusFound)
		case "/slow":
			time.Sleep(300 * time.Millisecond)
		}
	}))
	defer srv.Close()
	p := testProber(srv.Listener.Addr().String(), nil)
	cases := []struct {
		query  string
		ok     bool
		status int
	}{
		{"/healthz", true, 200},
		{"/broken", false, 503},
		{"/moved", true, 302}, // redirects are reported, not followed
		{"/slow&timeout_ms=50", false, 0},
	}
	for _, c := range cases {
		code, r := get(t, p, "/http?url=http://orders.demo:8000"+c.query)
		if code != 200 || r.OK != c.ok || r.StatusCode != c.status {
			t.Errorf("%s: got %d %+v", c.query, code, r)
		}
	}
}

func TestRefusals(t *testing.T) {
	p := testProber("", errors.New("must not dial"))
	for _, path := range []string{
		"/dns?host=google.com",
		"/tcp?host=10.0.0.1&port=80",
		"/tcp?host=orders",
		"/tcp?host=orders&port=70000",
		"/http?url=http://169.254.169.254/latest",
		"/http?url=https://orders.demo/",
		"/http?url=file:///etc/passwd",
		"/http?url=" + url.QueryEscape("http://user:pw@orders/"),
		"/http?url=%3A",
	} {
		if code, r := get(t, p, path); code != http.StatusBadRequest || r.OK || r.Error == "" {
			t.Errorf("%s: got %d %+v", path, code, r)
		}
	}
}

func TestHealthzAndMetrics(t *testing.T) {
	p := testProber("", errors.New("refused"))
	if code, r := get(t, p, "/healthz"); code != 200 || !r.OK {
		t.Errorf("healthz: %d %+v", code, r)
	}
	p.resolver = fakeResolver{ips: []string{"10.43.0.7"}}
	get(t, p, "/dns?host=orders")
	get(t, p, "/tcp?host=orders&port=1")
	rec := httptest.NewRecorder()
	newMux(p).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	for _, want := range []string{
		`probe_checks_total{kind="dns",ok="true"} 1`,
		`probe_checks_total{kind="tcp",ok="false"} 1`,
		`probe_check_duration_seconds_bucket{kind="dns",le="+Inf"} 1`,
		`probe_check_duration_seconds_count{kind="tcp"} 1`,
	} {
		if !strings.Contains(rec.Body.String(), want+"\n") {
			t.Errorf("missing %q in\n%s", want, rec.Body)
		}
	}
}

func TestTimeoutIsBounded(t *testing.T) {
	for query, want := range map[string]time.Duration{"": time.Second, "timeout_ms=x": time.Second, "timeout_ms=-1": time.Second, "timeout_ms=20": 20 * time.Millisecond, "timeout_ms=999999": maxTimeout} {
		q, _ := url.ParseQuery(query)
		if got := timeout(q, time.Second); got != want {
			t.Errorf("timeout(%q) = %v, want %v", query, got, want)
		}
	}
}

func TestServeShutsDownCleanly(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- serve(ctx, listener, newMux(testProber("", nil))) }()
	resp, err := http.Get("http://" + listener.Addr().String() + "/healthz")
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("healthz: %v %v", resp, err)
	}
	_ = resp.Body.Close()
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(6 * time.Second):
		t.Fatal("serve did not return")
	}
}
