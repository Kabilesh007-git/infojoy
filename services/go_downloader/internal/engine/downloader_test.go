package engine

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestRetryOn429AndIntegrity(t *testing.T) {
	payload := bytes.Repeat([]byte("INFOJOY_GO_TEST_0123456789"), 1024*100) // ~2.6 MB
	sum := sha256.Sum256(payload)
	expectedSHA := hex.EncodeToString(sum[:])

	var reqCount atomic.Int32
	mux := http.NewServeMux()
	mux.HandleFunc("/movie.mp4", func(w http.ResponseWriter, r *http.Request) {
		n := reqCount.Add(1)
		w.Header().Set("Accept-Ranges", "bytes")
		if r.Method == http.MethodHead {
			w.Header().Set("Content-Length", strconv.Itoa(len(payload)))
			w.WriteHeader(http.StatusOK)
			return
		}
		if n == 2 {
			w.Header().Set("Retry-After", "1")
			w.WriteHeader(http.StatusTooManyRequests)
			return
		}
		rng := r.Header.Get("Range")
		if strings.HasPrefix(rng, "bytes=") {
			parts := strings.SplitN(strings.TrimPrefix(rng, "bytes="), "-", 2)
			start, _ := strconv.Atoi(parts[0])
			end := len(payload) - 1
			if parts[1] != "" {
				if e, err := strconv.Atoi(parts[1]); err == nil && e < end {
					end = e
				}
			}
			chunk := payload[start : end+1]
			w.Header().Set("Content-Length", strconv.Itoa(len(chunk)))
			w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", start, end, len(payload)))
			w.WriteHeader(http.StatusPartialContent)
			_, _ = w.Write(chunk)
			return
		}
		w.Header().Set("Content-Length", strconv.Itoa(len(payload)))
		_, _ = w.Write(payload)
	})

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	srv := &http.Server{Handler: mux}
	go func() { _ = srv.Serve(ln) }()
	defer srv.Close()

	tmp := t.TempDir()
	dl := NewDownloader(24, 5*time.Second, 10*time.Second)
	defer dl.CloseIdleConnections()

	st, err := dl.Execute(context.Background(), JobSpec{
		JobID:     "job_retry_1",
		OwnerID:   "user_a",
		URL:       "http://" + ln.Addr().String() + "/movie.mp4",
		MovieName: "TestMovie",
		Quality:   "1080p",
		OutputDir: tmp,
		VerifySHA: expectedSHA,
	}, nil)
	if err != nil || !st.Completed {
		t.Fatalf("expected completed download after 429 retry, got err=%v status=%+v", err, st)
	}
	if !strings.Contains(st.Filename, OwnerStorageTag("user_a")) {
		t.Fatalf("expected per-owner isolated folder, got %s", st.Filename)
	}
}

func TestImmediateCancellation(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/slow.mp4", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Length", "10485760")
		w.Header().Set("Accept-Ranges", "bytes")
		if r.Method == http.MethodHead {
			w.WriteHeader(http.StatusOK)
			return
		}
		w.WriteHeader(http.StatusOK)
		time.Sleep(5 * time.Second)
	})

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	srv := &http.Server{Handler: mux}
	go func() { _ = srv.Serve(ln) }()
	defer srv.Close()

	tmp := t.TempDir()
	dl := NewDownloader(24, 5*time.Second, 10*time.Second)
	defer dl.CloseIdleConnections()

	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()

	st, err := dl.Execute(ctx, JobSpec{
		JobID:     "job_cancel_1",
		OwnerID:   "user_b",
		URL:       "http://" + ln.Addr().String() + "/slow.mp4",
		MovieName: "SlowMovie",
		OutputDir: tmp,
	}, nil)
	if !errors.Is(err, ErrCancelled) || !st.Cancelled {
		t.Fatalf("expected ErrCancelled, got err=%v status=%+v", err, st)
	}
	matches, _ := filepath.Glob(filepath.Join(tmp, "*", "*.part"))
	if len(matches) != 0 {
		t.Fatalf("expected .part file cleanup on cancel, found %v", matches)
	}
	if _, err := os.Stat(st.Filename); err == nil {
		t.Fatalf("expected no finalized file on cancel")
	}
}
