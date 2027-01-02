package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math"
	"net"
	"net/http"
	"os"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"infojoy/go_downloader/internal/engine"
)

const payloadSize = 4 * 1024 * 1024 // 4 MB deterministic test file matching tests/download_benchmark.py

type benchRow struct {
	ConcurrentJobs   int     `json:"concurrent_jobs"`
	AvgJobMBps       float64 `json:"avg_job_mbps"`
	AggregateMBps    float64 `json:"aggregate_mbps"`
	FailurePct       float64 `json:"failure_pct"`
	TimeoutPct       float64 `json:"timeout_pct"`
	CPUPct           float64 `json:"cpu_pct"`
	PeakMemMB        float64 `json:"peak_mem_mb"`
	AvgStreamsPerJob float64 `json:"avg_streams_per_job"`
	ElapsedS         float64 `json:"elapsed_s"`
}

func buildPayload() ([]byte, string) {
	pattern := []byte("INFOJOY_BENCHMARK_VIDEO_STREAM_0123456789ABCDEF")
	buf := bytes.Repeat(pattern, (payloadSize/len(pattern))+1)[:payloadSize]
	sum := sha256.Sum256(buf)
	return buf, hex.EncodeToString(sum[:])
}

func startRangeServer(payload []byte) (string, func()) {
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "video/mp4")
		w.Header().Set("Accept-Ranges", "bytes")
		if r.Method == http.MethodHead {
			w.Header().Set("Content-Length", strconv.Itoa(len(payload)))
			w.WriteHeader(http.StatusOK)
			return
		}
		rng := r.Header.Get("Range")
		if strings.HasPrefix(rng, "bytes=") {
			spec := strings.Split(strings.TrimPrefix(rng, "bytes="), ",")[0]
			parts := strings.SplitN(strings.TrimSpace(spec), "-", 2)
			start, _ := strconv.Atoi(parts[0])
			end := len(payload) - 1
			if len(parts) == 2 && parts[1] != "" {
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
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(payload)
	})

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		panic(err)
	}
	srv := &http.Server{Handler: mux}
	go func() { _ = srv.Serve(ln) }()
	return "http://" + ln.Addr().String(), func() { _ = srv.Close() }
}

func processCPUTime() time.Duration {
	var ru syscall.Rusage
	if err := syscall.Getrusage(syscall.RUSAGE_SELF, &ru); err != nil {
		return 0
	}
	u := time.Duration(ru.Utime.Sec)*time.Second + time.Duration(ru.Utime.Usec)*time.Microsecond
	s := time.Duration(ru.Stime.Sec)*time.Second + time.Duration(ru.Stime.Usec)*time.Microsecond
	return u + s
}

func main() {
	payload, sha := buildPayload()
	baseURL, closeSrv := startRangeServer(payload)
	defer closeSrv()

	tmpDir, err := os.MkdirTemp("", "infojoy-go-bench-*")
	if err != nil {
		panic(err)
	}
	defer os.RemoveAll(tmpDir)

	dl := engine.NewDownloader(24, 8*time.Second, 20*time.Second)
	defer dl.CloseIdleConnections()

	tiers := []int{1, 2, 5, 10, 20}
	for _, tier := range tiers {
		runtime.GC()
		var m0 runtime.MemStats
		runtime.ReadMemStats(&m0)

		cpu0 := processCPUTime()
		wall0 := time.Now()

		var wg sync.WaitGroup
		var okCount atomic.Int64
		var failCount atomic.Int64
		var sumSpeedBits atomic.Uint64
		var sumConns atomic.Int64

		for i := 0; i < tier; i++ {
			wg.Add(1)
			go func(idx int) {
				defer wg.Done()
				t0 := time.Now()
				st, err := dl.Execute(context.Background(), engine.JobSpec{
					JobID:     fmt.Sprintf("go_job_%02d", idx),
					OwnerID:   fmt.Sprintf("bench_user_%d", idx),
					URL:       fmt.Sprintf("%s/bench_%d.mp4", baseURL, idx),
					MovieName: fmt.Sprintf("BenchMovie_%d", idx),
					Quality:   "1080p",
					OutputDir: tmpDir,
					VerifySHA: sha,
				}, nil)
				if err != nil || !st.Completed {
					failCount.Add(1)
					return
				}
				el := time.Since(t0).Seconds()
				if el <= 0 {
					el = 0.001
				}
				mbps := (float64(payloadSize) / (1024 * 1024)) / el
				okCount.Add(1)
				sumConns.Add(int64(st.Connections))
				for {
					old := sumSpeedBits.Load()
					curVal := math.Float64frombits(old) + mbps
					if sumSpeedBits.CompareAndSwap(old, math.Float64bits(curVal)) {
						break
					}
				}
			}(i)
		}
		wg.Wait()

		wallElapsed := time.Since(wall0).Seconds()
		if wallElapsed <= 0 {
			wallElapsed = 0.001
		}
		cpuElapsed := processCPUTime() - cpu0

		var m1 runtime.MemStats
		runtime.ReadMemStats(&m1)
		peakMB := float64(m1.HeapInuse) / (1024 * 1024)

		ok := okCount.Load()
		aggMBps := math.Float64frombits(sumSpeedBits.Load())
		avgMBps := 0.0
		avgConns := 0.0
		if ok > 0 {
			avgMBps = aggMBps / float64(ok)
			avgConns = float64(sumConns.Load()) / float64(ok)
		}

		row := benchRow{
			ConcurrentJobs:   tier,
			AvgJobMBps:       round2(avgMBps),
			AggregateMBps:    round2(aggMBps),
			FailurePct:       round2((float64(failCount.Load()) / float64(tier)) * 100.0),
			TimeoutPct:       0.0,
			CPUPct:           round2((cpuElapsed.Seconds() / wallElapsed) * 100.0),
			PeakMemMB:        round2(peakMB),
			AvgStreamsPerJob: round2(avgConns),
			ElapsedS:         round3(wallElapsed),
		}
		b, _ := json.Marshal(row)
		fmt.Println(string(b))
	}
}

func round2(v float64) float64 { return float64(int(v*100+0.5)) / 100 }
func round3(v float64) float64 { return float64(int(v*1000+0.5)) / 1000 }
