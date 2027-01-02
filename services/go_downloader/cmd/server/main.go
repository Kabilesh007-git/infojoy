package main

import (
	"context"
	"encoding/json"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"infojoy/go_downloader/internal/engine"
	"infojoy/go_downloader/internal/redis"
)

type queuedJob struct {
	JobID     string `json:"job_id"`
	OwnerID   string `json:"owner_id"`
	URL       string `json:"url"`
	MovieName string `json:"movie_name"`
	Quality   string `json:"quality"`
	Filename  string `json:"filename"`
	VerifySHA string `json:"verify_sha"`
}

func main() {
	listenAddr := envOr("INFOJOY_GO_LISTEN", ":8090")
	redisAddr := envOr("INFOJOY_REDIS_ADDR", "127.0.0.1:6379")
	queueKey := envOr("INFOJOY_REDIS_QUEUE", "infojoy:queue:downloads")
	keyPrefix := envOr("INFOJOY_REDIS_PREFIX", "infojoy:job:")
	outputDir := envOr("INFOJOY_DOWNLOAD_DIR", "downloads")
	maxWorkers := envInt("INFOJOY_GO_MAX_JOBS", 20)
	streamBudget := envInt("INFOJOY_GLOBAL_STREAM_BUDGET", 24)

	dl := engine.NewDownloader(streamBudget, 8*time.Second, 20*time.Second)
	defer dl.CloseIdleConnections()

	var rdb *redis.Client
	if redisAddr != "" {
		c := redis.NewClient(redisAddr, 2*time.Second)
		if err := c.Ping(); err == nil {
			rdb = c
			log.Printf("[go-downloader] connected to Redis at %s", redisAddr)
		} else {
			log.Printf("[go-downloader] Redis unavailable (%v); running HTTP-only mode", err)
		}
	}

	rootCtx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	jobCh := make(chan queuedJob, maxWorkers*2)
	var cancels sync.Map // job_id -> context.CancelFunc

	runJob := func(j queuedJob) {
		jobCtx, cancel := context.WithCancel(rootCtx)
		cancels.Store(j.JobID, cancel)
		defer func() {
			cancel()
			cancels.Delete(j.JobID)
		}()

		// Poll Redis cancel key if Redis is active
		if rdb != nil {
			go func() {
				t := time.NewTicker(500 * time.Millisecond)
				defer t.Stop()
				for {
					select {
					case <-jobCtx.Done():
						return
					case <-t.C:
						if ok, err := rdb.Exists(keyPrefix + "cancel:" + j.JobID); err == nil && ok {
							cancel()
							return
						}
					}
				}
			}()
		}

		spec := engine.JobSpec{
			JobID:     j.JobID,
			OwnerID:   j.OwnerID,
			URL:       j.URL,
			MovieName: j.MovieName,
			Quality:   j.Quality,
			Filename:  j.Filename,
			OutputDir: outputDir,
			VerifySHA: j.VerifySHA,
		}

		var lastPush time.Time
		dl.Execute(jobCtx, spec, func(st engine.JobStatus) {
			if rdb == nil {
				return
			}
			now := time.Now()
			if st.Running && now.Sub(lastPush) < 250*time.Millisecond {
				return
			}
			lastPush = now
			if raw, err := json.Marshal(st); err == nil {
				_ = rdb.SetEX(keyPrefix+j.JobID, 600, string(raw))
				if j.OwnerID != "" {
					_ = rdb.ZAdd(keyPrefix+"owner:"+j.OwnerID, st.UpdatedAt, j.JobID)
					_ = rdb.Expire(keyPrefix+"owner:"+j.OwnerID, 600)
				}
			}
		})
	}

	var wg sync.WaitGroup
	for i := 0; i < maxWorkers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := range jobCh {
				runJob(j)
			}
		}()
	}

	if rdb != nil {
		go func() {
			for {
				select {
				case <-rootCtx.Done():
					return
				default:
					raw, err := rdb.LPop(queueKey)
					if err != nil || raw == "" {
						time.Sleep(100 * time.Millisecond)
						continue
					}
					var j queuedJob
					if err := json.Unmarshal([]byte(raw), &j); err == nil && j.URL != "" {
						jobCh <- j
					}
				}
			}
		}()
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"ok":          true,
			"service":     "infojoy-go-downloader",
			"max_workers": maxWorkers,
			"redis":       rdb != nil,
		})
	})
	mux.HandleFunc("/jobs", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		var j queuedJob
		if err := json.NewDecoder(r.Body).Decode(&j); err != nil || j.URL == "" || j.JobID == "" {
			http.Error(w, "invalid job payload", http.StatusBadRequest)
			return
		}
		select {
		case jobCh <- j:
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusAccepted)
			_ = json.NewEncoder(w).Encode(map[string]string{"status": "queued", "job_id": j.JobID})
		default:
			http.Error(w, "worker queue full", http.StatusServiceUnavailable)
		}
	})
	mux.HandleFunc("/jobs/", func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/cancel") {
			id := strings.TrimSuffix(strings.TrimPrefix(r.URL.Path, "/jobs/"), "/cancel")
			if fn, ok := cancels.Load(id); ok {
				fn.(context.CancelFunc)()
			}
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "job_id": id})
			return
		}
		http.NotFound(w, r)
	})

	srv := &http.Server{Addr: listenAddr, Handler: mux}
	go func() {
		<-rootCtx.Done()
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(ctx)
		close(jobCh)
	}()

	log.Printf("[go-downloader] listening on %s (workers=%d, stream_budget=%d)", listenAddr, maxWorkers, streamBudget)
	if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		log.Fatalf("server error: %v", err)
	}
	wg.Wait()
}

func envOr(k, fallback string) string {
	if v := strings.TrimSpace(os.Getenv(k)); v != "" {
		return v
	}
	return fallback
}

func envInt(k string, fallback int) int {
	if v := strings.TrimSpace(os.Getenv(k)); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n > 0 {
			return n
		}
	}
	return fallback
}
