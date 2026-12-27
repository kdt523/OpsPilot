// Command probe is the OpsPilot in-cluster network probe: DNS, TCP and HTTP checks for the agent.
package main

import (
	"context"
	"errors"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"
)

func newMux(p *Prober) *http.ServeMux {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /dns", p.DNS)
	mux.HandleFunc("GET /tcp", p.TCP)
	mux.HandleFunc("GET /http", p.HTTP)
	mux.Handle("GET /metrics", p.metrics)
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		reply(w, http.StatusOK, map[string]bool{"ok": true})
	})
	return mux
}

// serve runs until ctx is cancelled, then lets running checks finish.
func serve(ctx context.Context, listener net.Listener, handler http.Handler) error {
	srv := &http.Server{Handler: handler, ReadHeaderTimeout: 5 * time.Second, WriteTimeout: 15 * time.Second}
	drained := make(chan error, 1)
	go func() {
		<-ctx.Done()
		shutdown, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		drained <- srv.Shutdown(shutdown)
	}()
	if err := srv.Serve(listener); !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	return <-drained
}

func main() {
	log := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	listener, err := net.Listen("tcp", ":8080")
	if err == nil {
		log.Info("probe listening", "addr", listener.Addr().String())
		err = serve(ctx, listener, newMux(NewProber(NewAllowlist(os.Getenv("PROBE_EXTRA_ALLOW")), log)))
	}
	if err != nil {
		log.Error("server failed", "error", err)
		os.Exit(1)
	}
}
