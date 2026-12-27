package main

import (
	"net/netip"
	"regexp"
	"strings"
)

// A service name, svc.namespace, or an in-cluster FQDN (SPEC 6.11).
var inCluster = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)?(\.svc(\.cluster\.local)?)?$`)

// Public names such as google.com look exactly like svc.namespace. Appending the cluster suffix
// (see clusterName) is what keeps them from ever resolving outside the cluster.
const clusterSuffix = ".svc.cluster.local"

// Allowlist decides which hosts may be probed.
type Allowlist struct {
	extra map[string]bool
}

// NewAllowlist reads the comma-separated PROBE_EXTRA_ALLOW value.
func NewAllowlist(extra string) Allowlist {
	hosts := map[string]bool{}
	for _, h := range strings.Split(extra, ",") {
		if h = strings.TrimSpace(h); h != "" {
			hosts[h] = true
		}
	}
	return Allowlist{extra: hosts}
}

// Resolve returns the name to look up for an allowed host, and false for any other host.
func (a Allowlist) Resolve(host string) (string, bool) {
	if a.extra[host] {
		return host, true
	}
	if _, err := netip.ParseAddr(host); err == nil || len(host) > 253 || !inCluster.MatchString(host) {
		return "", false
	}
	return clusterName(host)
}

// clusterName turns an in-cluster name into an absolute one. The trailing dot stops the resolver
// from trying search domains, so nothing is ever looked up outside the cluster.
func clusterName(host string) (string, bool) {
	name := strings.TrimSuffix(strings.TrimSuffix(host, ".cluster.local"), ".svc")
	if publicTLD[name[strings.LastIndex(name, ".")+1:]] && strings.Contains(name, ".") {
		return "", false
	}
	if !strings.Contains(name, ".") {
		return host, true // resolved in the probe's own namespace through the search domains
	}
	return name + clusterSuffix + ".", true
}

// Well-known TLDs get a clear "host not allowed" instead of a confusing "no such host".
var publicTLD = map[string]bool{"com": true, "net": true, "org": true, "io": true, "dev": true, "ai": true, "co": true, "internal": true, "local": true}
