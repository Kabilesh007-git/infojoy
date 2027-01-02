package engine

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"math/rand"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	DefaultGlobalStreamBudget = 24
	MinMultipartSize          = 2 * 1024 * 1024
	ReadBufferSize            = 256 * 1024
	MaxSegmentRetries         = 4
	MaxRateLimitRetries       = 5
)

var (
	ErrCancelled         = errors.New("download cancelled")
	ErrIntegrityMismatch = errors.New("file verification failed: size mismatch")
)

// JobSpec describes a single download request with per-user isolation metadata.
type JobSpec struct {
	JobID      string
	OwnerID    string
	URL        string
	MovieName  string
	Quality    string
	Filename   string
	OutputDir  string
	VerifySHA  string
}

// JobStatus mirrors the JSON snapshot schema consumed by INFOJOY's Flask API.
type JobStatus struct {
	JobID           string  `json:"job_id"`
	OwnerID         string  `json:"owner_id"`
	Status          string  `json:"status"`
	Running         bool    `json:"running"`
	Completed       bool    `json:"completed"`
	Cancelled       bool    `json:"cancelled"`
	CancelRequested bool    `json:"cancel_requested"`
	MovieName       string  `json:"movie_name"`
	Quality         string  `json:"quality"`
	Percentage      float64 `json:"percentage"`
	Downloaded      int64   `json:"downloaded"`
	Total           int64   `json:"total"`
	SpeedMBps       float64 `json:"speed"`
	Connections     int     `json:"connections"`
	Mode            string  `json:"mode"`
	Filename        string  `json:"filename"`
	FileBasename    string  `json:"file_basename"`
	Error           string  `json:"error,omitempty"`
	ErrorCode       string  `json:"error_code,omitempty"`
	Message         string  `json:"message"`
	UpdatedAt       float64 `json:"_updated_at"`
}

// StatusCallback is invoked periodically with a copy of the current JobStatus.
type StatusCallback func(status JobStatus)

// Downloader manages HTTP connection pooling, global stream budgeting, and concurrent jobs.
type Downloader struct {
	client             *http.Client
	globalStreamBudget int
	activeJobs         atomic.Int64
	finalizeMu         sync.Mutex
}

// NewDownloader creates a Downloader with a single shared keep-alive http.Transport.
func NewDownloader(globalStreamBudget int, connectTimeout, readTimeout time.Duration) *Downloader {
	if globalStreamBudget < 8 {
		globalStreamBudget = DefaultGlobalStreamBudget
	}
	if connectTimeout <= 0 {
		connectTimeout = 8 * time.Second
	}
	if readTimeout <= 0 {
		readTimeout = 20 * time.Second
	}

	transport := &http.Transport{
		Proxy: http.ProxyFromEnvironment,
		DialContext: (&net.Dialer{
			Timeout:   connectTimeout,
			KeepAlive: 30 * time.Second,
		}).DialContext,
		ForceAttemptHTTP2:     true,
		MaxIdleConns:          128,
		MaxIdleConnsPerHost:   32,
		IdleConnTimeout:       90 * time.Second,
		TLSHandshakeTimeout:   connectTimeout,
		ResponseHeaderTimeout: readTimeout,
		ExpectContinueTimeout: 1 * time.Second,
	}

	return &Downloader{
		client: &http.Client{
			Transport: transport,
		},
		globalStreamBudget: globalStreamBudget,
	}
}

// CloseIdleConnections releases idle pooled connections.
func (d *Downloader) CloseIdleConnections() {
	d.client.CloseIdleConnections()
}

// OwnerStorageTag returns the deterministic per-owner directory name matching storage.py.
func OwnerStorageTag(ownerID string) string {
	clean := strings.TrimSpace(ownerID)
	if clean == "" {
		return ""
	}
	sum := sha256.Sum256([]byte(clean))
	return "u_" + hex.EncodeToString(sum[:])[:16]
}

// Execute runs a single download job with range splitting, retry/backoff, cancellation, and integrity check.
func (d *Downloader) Execute(ctx context.Context, spec JobSpec, onStatus StatusCallback) (JobStatus, error) {
	d.activeJobs.Add(1)
	defer d.activeJobs.Add(-1)

	folder, targetPath, partPath := resolvePaths(spec)
	if err := os.MkdirAll(folder, 0o755); err != nil {
		return d.failStatus(spec, targetPath, "STORAGE_ERROR", err.Error()), err
	}

	emit := func(st JobStatus) {
		st.UpdatedAt = float64(time.Now().UnixNano()) / 1e9
		if onStatus != nil {
			onStatus(st)
		}
	}

	if ctx.Err() != nil {
		_ = os.Remove(partPath)
		st := d.cancelStatus(spec, targetPath)
		emit(st)
		return st, ErrCancelled
	}

	probe, err := d.probeURL(ctx, spec.URL)
	if err != nil {
		if errors.Is(err, context.Canceled) || ctx.Err() != nil {
			_ = os.Remove(partPath)
			st := d.cancelStatus(spec, targetPath)
			emit(st)
			return st, ErrCancelled
		}
		st := d.failStatus(spec, targetPath, classifyError(err), err.Error())
		emit(st)
		return st, err
	}

	workers := d.chooseWorkerCount(probe.totalSize)
	if !probe.supportsRanges || probe.totalSize < MinMultipartSize {
		workers = 1
	}

	startTime := time.Now()
	var downloaded atomic.Int64

	if workers > 1 {
		err = d.downloadMultipart(ctx, probe.finalURL, partPath, probe.totalSize, workers, &downloaded, func() {
			emit(d.progressStatus(spec, targetPath, downloaded.Load(), probe.totalSize, workers, startTime))
		})
	} else {
		err = d.downloadSingle(ctx, probe.finalURL, partPath, probe.totalSize, &downloaded, func() {
			emit(d.progressStatus(spec, targetPath, downloaded.Load(), probe.totalSize, 1, startTime))
		})
	}

	if err != nil {
		_ = os.Remove(partPath)
		if errors.Is(err, context.Canceled) || errors.Is(err, ErrCancelled) || ctx.Err() != nil {
			st := d.cancelStatus(spec, targetPath)
			emit(st)
			return st, ErrCancelled
		}
		st := d.failStatus(spec, targetPath, classifyError(err), err.Error())
		emit(st)
		return st, err
	}

	if err := verifyFile(partPath, probe.totalSize, spec.VerifySHA); err != nil {
		_ = os.Remove(partPath)
		st := d.failStatus(spec, targetPath, "FILE_VERIFICATION_FAILED", err.Error())
		emit(st)
		return st, err
	}

	finalPath, err := d.finalizeFile(partPath, targetPath)
	if err != nil {
		st := d.failStatus(spec, targetPath, "STORAGE_ERROR", err.Error())
		emit(st)
		return st, err
	}

	elapsed := time.Since(startTime).Seconds()
	if elapsed <= 0 {
		elapsed = 0.001
	}
	finalBytes := downloaded.Load()
	st := JobStatus{
		JobID:        spec.JobID,
		OwnerID:      spec.OwnerID,
		Status:       "completed",
		Running:      false,
		Completed:    true,
		MovieName:    spec.MovieName,
		Quality:      spec.Quality,
		Percentage:   100,
		Downloaded:   finalBytes,
		Total:        probe.totalSize,
		SpeedMBps:    (float64(finalBytes) / (1024 * 1024)) / elapsed,
		Connections:  workers,
		Mode:         fmt.Sprintf("Go (%dx streams)", workers),
		Filename:     finalPath,
		FileBasename: filepath.Base(finalPath),
		Message:      fmt.Sprintf("%s download completed", spec.MovieName),
		UpdatedAt:    float64(time.Now().UnixNano()) / 1e9,
	}
	emit(st)
	return st, nil
}

type probeResult struct {
	finalURL       string
	totalSize      int64
	supportsRanges bool
}

func (d *Downloader) probeURL(ctx context.Context, rawURL string) (probeResult, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodHead, rawURL, nil)
	if err != nil {
		return probeResult{}, err
	}
	resp, err := d.client.Do(req)
	if err == nil {
		defer resp.Body.Close()
		_, _ = io.Copy(io.Discard, resp.Body)
		if resp.StatusCode >= 200 && resp.StatusCode < 300 {
			size := resp.ContentLength
			if size < 0 {
				size = 0
			}
			ranges := strings.Contains(strings.ToLower(resp.Header.Get("Accept-Ranges")), "bytes")
			return probeResult{
				finalURL:       resp.Request.URL.String(),
				totalSize:      size,
				supportsRanges: ranges && size > 0,
			}, nil
		}
	}

	// Fallback: GET bytes=0-0
	req2, err := http.NewRequestWithContext(ctx, http.MethodGet, rawURL, nil)
	if err != nil {
		return probeResult{}, err
	}
	req2.Header.Set("Range", "bytes=0-0")
	resp2, err := d.client.Do(req2)
	if err != nil {
		return probeResult{}, err
	}
	defer resp2.Body.Close()
	_, _ = io.Copy(io.Discard, resp2.Body)

	if resp2.StatusCode == http.StatusPartialContent {
		total := parseContentRangeTotal(resp2.Header.Get("Content-Range"))
		return probeResult{
			finalURL:       resp2.Request.URL.String(),
			totalSize:      total,
			supportsRanges: total > 0,
		}, nil
	}
	if resp2.StatusCode >= 200 && resp2.StatusCode < 300 {
		size := resp2.ContentLength
		if size < 0 {
			size = 0
		}
		return probeResult{
			finalURL:       resp2.Request.URL.String(),
			totalSize:      size,
			supportsRanges: false,
		}, nil
	}
	return probeResult{}, &httpStatusError{code: resp2.StatusCode}
}

type segment struct {
	start int64
	end   int64
}

func (d *Downloader) downloadMultipart(
	ctx context.Context,
	url string,
	partPath string,
	totalSize int64,
	workers int,
	downloaded *atomic.Int64,
	onProgress func(),
) error {
	fh, err := os.OpenFile(partPath, os.O_CREATE|os.O_RDWR|os.O_TRUNC, 0o644)
	if err != nil {
		return err
	}
	defer fh.Close()

	if err := fh.Truncate(totalSize); err != nil {
		return err
	}

	segSize := chooseSegmentSize(totalSize)
	segCh := make(chan segment, 256)
	go func() {
		defer close(segCh)
		for offset := int64(0); offset < totalSize; offset += segSize {
			end := offset + segSize - 1
			if end >= totalSize {
				end = totalSize - 1
			}
			select {
			case segCh <- segment{start: offset, end: end}:
			case <-ctx.Done():
				return
			}
		}
	}()

	subCtx, cancelAll := context.WithCancel(ctx)
	defer cancelAll()

	var firstErr error
	var errOnce sync.Once
	setErr := func(e error) {
		errOnce.Do(func() {
			firstErr = e
			cancelAll()
		})
	}

	var wg sync.WaitGroup
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			buf := make([]byte, ReadBufferSize)
			for seg := range segCh {
				if subCtx.Err() != nil {
					return
				}
				if err := d.fetchSegmentWithRetry(subCtx, url, fh, seg, buf, downloaded, onProgress); err != nil {
					setErr(err)
					return
				}
			}
		}()
	}

	wg.Wait()
	return firstErr
}

func (d *Downloader) fetchSegmentWithRetry(
	ctx context.Context,
	url string,
	fh *os.File,
	seg segment,
	buf []byte,
	downloaded *atomic.Int64,
	onProgress func(),
) error {
	cursor := seg.start
	attempts := 0
	rateLimits := 0

	for cursor <= seg.end {
		if ctx.Err() != nil {
			return ErrCancelled
		}

		req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
		if err != nil {
			return err
		}
		req.Header.Set("Range", fmt.Sprintf("bytes=%d-%d", cursor, seg.end))

		resp, err := d.client.Do(req)
		if err != nil {
			if ctx.Err() != nil {
				return ErrCancelled
			}
			attempts++
			if attempts >= MaxSegmentRetries {
				return err
			}
			if !sleepCtx(ctx, retryDelay(attempts, "")) {
				return ErrCancelled
			}
			continue
		}

		if resp.StatusCode == http.StatusTooManyRequests || resp.StatusCode == http.StatusServiceUnavailable {
			ra := resp.Header.Get("Retry-After")
			resp.Body.Close()
			rateLimits++
			if rateLimits >= MaxRateLimitRetries {
				return &httpStatusError{code: resp.StatusCode}
			}
			if !sleepCtx(ctx, retryDelay(rateLimits, ra)) {
				return ErrCancelled
			}
			continue
		}

		if resp.StatusCode != http.StatusPartialContent && resp.StatusCode != http.StatusOK {
			resp.Body.Close()
			return &httpStatusError{code: resp.StatusCode}
		}

		var segErr error
		for cursor <= seg.end {
			n, rErr := resp.Body.Read(buf)
			if n > 0 {
				remaining := (seg.end - cursor) + 1
				toWrite := int64(n)
				if toWrite > remaining {
					toWrite = remaining
				}
				if _, wErr := fh.WriteAt(buf[:toWrite], cursor); wErr != nil {
					segErr = wErr
					break
				}
				cursor += toWrite
				downloaded.Add(toWrite)
				if onProgress != nil {
					onProgress()
				}
			}
			if rErr != nil {
				if rErr != io.EOF {
					segErr = rErr
				}
				break
			}
		}
		resp.Body.Close()

		if segErr != nil {
			if ctx.Err() != nil {
				return ErrCancelled
			}
			attempts++
			if attempts >= MaxSegmentRetries {
				return segErr
			}
			if !sleepCtx(ctx, retryDelay(attempts, "")) {
				return ErrCancelled
			}
			continue
		}

		if cursor <= seg.end {
			attempts++
			if attempts >= MaxSegmentRetries {
				return io.ErrUnexpectedEOF
			}
			if !sleepCtx(ctx, retryDelay(attempts, "")) {
				return ErrCancelled
			}
		}
	}
	return nil
}

func (d *Downloader) downloadSingle(
	ctx context.Context,
	url string,
	partPath string,
	totalSize int64,
	downloaded *atomic.Int64,
	onProgress func(),
) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return err
	}
	resp, err := d.client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return &httpStatusError{code: resp.StatusCode}
	}

	fh, err := os.OpenFile(partPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
	if err != nil {
		return err
	}
	defer fh.Close()

	buf := make([]byte, ReadBufferSize)
	for {
		if ctx.Err() != nil {
			return ErrCancelled
		}
		n, rErr := resp.Body.Read(buf)
		if n > 0 {
			if _, wErr := fh.Write(buf[:n]); wErr != nil {
				return wErr
			}
			downloaded.Add(int64(n))
			if onProgress != nil {
				onProgress()
			}
		}
		if rErr != nil {
			if rErr == io.EOF {
				break
			}
			return rErr
		}
	}

	if totalSize > 0 && downloaded.Load() < totalSize {
		return ErrIntegrityMismatch
	}
	return nil
}

func (d *Downloader) chooseWorkerCount(totalSize int64) int {
	base := 12
	switch {
	case totalSize < 4*1024*1024:
		base = 4
	case totalSize < 16*1024*1024:
		base = 6
	case totalSize < 64*1024*1024:
		base = 8
	}
	active := int(d.activeJobs.Load())
	if active <= 1 {
		return base
	}
	fair := d.globalStreamBudget / active
	if fair < 2 {
		fair = 2
	}
	if fair < base {
		return fair
	}
	return base
}

func chooseSegmentSize(totalSize int64) int64 {
	if totalSize < 32*1024*1024 {
		return 2 * 1024 * 1024
	}
	if totalSize < 256*1024*1024 {
		return 4 * 1024 * 1024
	}
	return 8 * 1024 * 1024
}

func resolvePaths(spec JobSpec) (folder, targetPath, partPath string) {
	baseDir := spec.OutputDir
	if baseDir == "" {
		baseDir = "downloads"
	}
	if tag := OwnerStorageTag(spec.OwnerID); tag != "" {
		folder = filepath.Join(baseDir, tag)
	} else {
		folder = baseDir
	}

	name := strings.TrimSpace(spec.Filename)
	if name == "" {
		name = strings.TrimSpace(spec.MovieName)
		if name == "" {
			name = "movie"
		}
		if spec.Quality != "" && !strings.Contains(strings.ToLower(name), strings.ToLower(spec.Quality)) {
			name = fmt.Sprintf("%s (%s)", name, spec.Quality)
		}
	}
	name = strings.TrimSuffix(name, ".mp4")
	for _, ch := range `<>:"/\|?*` {
		name = strings.ReplaceAll(name, string(ch), "_")
	}
	targetPath = filepath.Join(folder, name+".mp4")
	if spec.OwnerID != "" {
		sum := sha256.Sum256([]byte(spec.OwnerID))
		partPath = fmt.Sprintf("%s.%s.part", targetPath, hex.EncodeToString(sum[:])[:10])
	} else {
		partPath = targetPath + ".part"
	}
	return folder, targetPath, partPath
}

func (d *Downloader) finalizeFile(partPath, targetPath string) (string, error) {
	d.finalizeMu.Lock()
	defer d.finalizeMu.Unlock()

	finalPath := targetPath
	if _, err := os.Stat(finalPath); err == nil {
		ext := filepath.Ext(targetPath)
		stem := strings.TrimSuffix(targetPath, ext)
		for i := 2; i < 200; i++ {
			cand := fmt.Sprintf("%s (%d)%s", stem, i, ext)
			if _, err := os.Stat(cand); os.IsNotExist(err) {
				finalPath = cand
				break
			}
		}
	}
	if err := os.Rename(partPath, finalPath); err != nil {
		return "", err
	}
	return finalPath, nil
}

func verifyFile(path string, expectedSize int64, expectedSHA string) error {
	info, err := os.Stat(path)
	if err != nil {
		return err
	}
	if expectedSize > 0 && info.Size() != expectedSize {
		return fmt.Errorf("%w: got %d, expected %d", ErrIntegrityMismatch, info.Size(), expectedSize)
	}
	if expectedSHA != "" {
		f, err := os.Open(path)
		if err != nil {
			return err
		}
		defer f.Close()
		h := sha256.New()
		if _, err := io.Copy(h, f); err != nil {
			return err
		}
		got := hex.EncodeToString(h.Sum(nil))
		if !strings.EqualFold(got, expectedSHA) {
			return fmt.Errorf("sha256 mismatch: got %s, expected %s", got, expectedSHA)
		}
	}
	return nil
}

func parseContentRangeTotal(cr string) int64 {
	idx := strings.LastIndex(cr, "/")
	if idx < 0 {
		return 0
	}
	val, err := strconv.ParseInt(strings.TrimSpace(cr[idx+1:]), 10, 64)
	if err != nil {
		return 0
	}
	return val
}

func retryDelay(attempt int, retryAfter string) time.Duration {
	if retryAfter != "" {
		if sec, err := strconv.Atoi(strings.TrimSpace(retryAfter)); err == nil && sec > 0 {
			if sec > 10 {
				sec = 10
			}
			return time.Duration(sec) * time.Second
		}
	}
	base := 150 * time.Millisecond
	delay := base * time.Duration(1<<uint(attempt-1))
	jitter := time.Duration(rand.Intn(100)) * time.Millisecond
	if delay > 5*time.Second {
		delay = 5 * time.Second
	}
	return delay + jitter
}

func sleepCtx(ctx context.Context, d time.Duration) bool {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-t.C:
		return true
	}
}

type httpStatusError struct {
	code int
}

func (e *httpStatusError) Error() string {
	return fmt.Sprintf("upstream returned HTTP %d", e.code)
}

func classifyError(err error) string {
	var se *httpStatusError
	if errors.As(err, &se) {
		switch se.code {
		case http.StatusTooManyRequests:
			return "RATE_LIMITED"
		case http.StatusForbidden:
			return "UPSTREAM_FORBIDDEN"
		case http.StatusNotFound:
			return "RESOURCE_NOT_FOUND"
		default:
			if se.code >= 500 {
				return "UPSTREAM_SERVER_ERROR"
			}
		}
	}
	if errors.Is(err, ErrIntegrityMismatch) {
		return "FILE_VERIFICATION_FAILED"
	}
	var netErr net.Error
	if errors.As(err, &netErr) && netErr.Timeout() {
		return "UPSTREAM_TIMEOUT"
	}
	return "DOWNLOAD_FAILED"
}

func (d *Downloader) progressStatus(spec JobSpec, targetPath string, dl, total int64, conns int, start time.Time) JobStatus {
	pct := 0.0
	if total > 0 {
		pct = (float64(dl) / float64(total)) * 100.0
		if pct > 100 {
			pct = 100
		}
	}
	elapsed := time.Since(start).Seconds()
	if elapsed <= 0 {
		elapsed = 0.001
	}
	return JobStatus{
		JobID:        spec.JobID,
		OwnerID:      spec.OwnerID,
		Status:       "downloading",
		Running:      true,
		MovieName:    spec.MovieName,
		Quality:      spec.Quality,
		Percentage:   pct,
		Downloaded:   dl,
		Total:        total,
		SpeedMBps:    (float64(dl) / (1024 * 1024)) / elapsed,
		Connections:  conns,
		Mode:         fmt.Sprintf("Go (%dx streams)", conns),
		Filename:     targetPath,
		FileBasename: filepath.Base(targetPath),
		Message:      fmt.Sprintf("Downloading %s...", spec.MovieName),
	}
}

func (d *Downloader) cancelStatus(spec JobSpec, targetPath string) JobStatus {
	return JobStatus{
		JobID:        spec.JobID,
		OwnerID:      spec.OwnerID,
		Status:       "cancelled",
		Cancelled:    true,
		MovieName:    spec.MovieName,
		Quality:      spec.Quality,
		Filename:     targetPath,
		FileBasename: filepath.Base(targetPath),
		ErrorCode:    "DOWNLOAD_CANCELLED",
		Message:      fmt.Sprintf("%s download cancelled", spec.MovieName),
		UpdatedAt:    float64(time.Now().UnixNano()) / 1e9,
	}
}

func (d *Downloader) failStatus(spec JobSpec, targetPath, code, msg string) JobStatus {
	return JobStatus{
		JobID:        spec.JobID,
		OwnerID:      spec.OwnerID,
		Status:       "failed",
		MovieName:    spec.MovieName,
		Quality:      spec.Quality,
		Filename:     targetPath,
		FileBasename: filepath.Base(targetPath),
		ErrorCode:    code,
		Error:        msg,
		Message:      msg,
		UpdatedAt:    float64(time.Now().UnixNano()) / 1e9,
	}
}
