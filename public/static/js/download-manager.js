/* INFOJOY in-website download manager.
 *
 * Downloads are tracked inside the website — progress, speed, ETA,
 * pause / resume / cancel / retry — instead of being handed straight
 * to the browser's download bar.
 *
 * Web (Vercel) mode: chunked HTTP Range requests through the existing
 * signed same-origin proxy (/web_stream_chunk, 3 MB server cap), so
 * progress comes from real bytes received. Chunks are written to disk
 * as they arrive via the File System Access API (showSaveFilePicker,
 * Edge/Chrome) when available. Without it, chunks accumulate in memory
 * and a blob save is triggered at completion — for very large files
 * that can exhaust tab memory, so above MAX_BLOB_BYTES the job fails
 * with an honest message and an explicit Direct Link button instead
 * of silently handing off to the browser.
 *
 * Local mode: the same dock UI is wired to /start_download, polling
 * /download_status, /cancel_download and /retry_download. Pause is
 * cancel + resume-on-retry (the server downloader keeps resume
 * metadata), which is how the backend already supports resuming.
 *
 * The final save to disk is always performed by the browser, so Edge
 * may still show its own entry at save time — all tracking lives here.
 */
(function () {
    "use strict";

    var MAX_CONCURRENT = 2;
    var CHUNK_BYTES = Math.floor(2.5 * 1024 * 1024); // 2.5 MB — safely under the proxy's 3.5 MB cap
    var WORKERS_PER_JOB = 6;
    var MAX_BLOB_BYTES = 450 * 1024 * 1024; // in-memory fallback ceiling
    var SEGMENTS = 8;

    /* ---------- pure helpers (also exercised by the Node harness) ---------- */
    function chunkRanges(total, chunkBytes) {
        var ranges = [];
        for (var off = 0; off < total; off += chunkBytes) {
            ranges.push([off, Math.min(total - 1, off + chunkBytes - 1)]);
        }
        return ranges;
    }
    function formatBytes(bytes) {
        bytes = Number(bytes) || 0;
        if (bytes >= 1024 * 1024 * 1024) return (bytes / (1024 * 1024 * 1024)).toFixed(2) + " GB";
        if (bytes >= 1024 * 1024) return (bytes / (1024 * 1024)).toFixed(1) + " MB";
        if (bytes >= 1024) return (bytes / 1024).toFixed(0) + " KB";
        return bytes + " B";
    }
    function formatDuration(seconds) {
        seconds = Math.max(0, Math.floor(Number(seconds) || 0));
        var h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60), s = seconds % 60;
        var pad = function (n) { return String(n).padStart(2, "0"); };
        return h > 0 ? pad(h) + ":" + pad(m) + ":" + pad(s) : pad(m) + ":" + pad(s);
    }
    function segmentFractions(ranges, doneSet, total) {
        var buckets = new Array(SEGMENTS).fill(0);
        if (!total) return buckets;
        ranges.forEach(function (range, idx) {
            if (!doneSet.has(idx)) return;
            /* A chunk can span several segment buckets; distribute by overlap. */
            var bucketSize = total / SEGMENTS;
            for (var b = 0; b < SEGMENTS; b++) {
                var overlap = Math.min(range[1] + 1, (b + 1) * bucketSize) -
                    Math.max(range[0], b * bucketSize);
                if (overlap > 0) buckets[b] += overlap;
            }
        });
        return buckets.map(function (bytes) {
            return Math.min(1, bytes / (total / SEGMENTS));
        });
    }
    if (typeof module !== "undefined" && module.exports) {
        module.exports = { chunkRanges: chunkRanges, formatBytes: formatBytes,
            formatDuration: formatDuration, segmentFractions: segmentFractions };
    }
    if (typeof document === "undefined") return;

    /* ---------- state ---------- */
    var jobs = [];
    var listeners = [];
    var seq = 0;

    var dock = document.getElementById("downloadDock");
    var listEl = document.getElementById("downloadDockList");
    if (!dock || !listEl) return;

    function escapeHtml(str) {
        return String(str == null ? "" : str)
            .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
    }
    function isActive(job) {
        return ["queued", "resolving", "validating", "connecting", "downloading", "cancelling", "finalizing", "paused"].indexOf(job.status) !== -1;
    }
    function runningCount() {
        return jobs.filter(function (j) {
            return ["resolving", "validating", "connecting", "downloading", "finalizing"].indexOf(j.status) !== -1;
        }).length;
    }
    function notify(job) {
        listeners.forEach(function (fn) { try { fn(job); } catch (e) { /* listener only */ } });
        updateBadges();
        syncElapsedTimer();
    }
    function updateBadges() {
        var count = jobs.filter(isActive).length;
        document.querySelectorAll(".dl-badge").forEach(function (badge) {
            badge.textContent = String(count);
            badge.classList.toggle("on", count > 0);
        });
    }

    /* ---------- dock rendering ---------- */
    var STATE_LABELS = {
        queued: "Queued", resolving: "Resolving", validating: "Validating",
        connecting: "Connecting", downloading: "Downloading",
        cancelling: "Cancelling", finalizing: "Finalizing",
        paused: "Paused", completed: "Completed", failed: "Failed", cancelled: "Cancelled"
    };

    function actionsHtml(job) {
        var btns = [];
        function btn(action, label, cls) {
            btns.push('<button type="button" class="dl-act ' + (cls || "") +
                '" data-action="' + action + '" data-job="' + job.id + '">' + label + "</button>");
        }
        if (job.status === "downloading" || job.status === "connecting") {
            btn("pause", "Pause"); btn("cancel", "Cancel", "danger");
        } else if (job.status === "resolving" || job.status === "validating") {
            btn("cancel", "Cancel", "danger");
        } else if (job.status === "cancelling") {
            btns.push('<button type="button" class="dl-act danger" disabled>Cancelling…</button>');
        } else if (job.status === "finalizing") {
            btns.push('<button type="button" class="dl-act" disabled>Finalizing…</button>');
        } else if (job.status === "queued") {
            btn("cancel", "Cancel", "danger");
        } else if (job.status === "paused") {
            btn("resume", "Resume", "primary"); btn("cancel", "Cancel", "danger");
        } else if (job.status === "failed") {
            btn("retry", "Retry", "primary");
            if (job.directUrl) {
                btns.push('<a class="dl-act" href="' + escapeHtml(job.directUrl) +
                    '" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer">Direct link</a>');
            }
            btn("remove", "Remove");
        } else if (job.status === "cancelled") {
            btn("retry", "Start again", "primary"); btn("remove", "Remove");
        } else if (job.status === "completed") {
            if (job.saveUrl) {
                btns.push('<a class="dl-act primary" href="' + escapeHtml(job.saveUrl) +
                    '" download="' + escapeHtml(job.filename) + '">Save file</a>');
            }
            btn("remove", "Remove");
        }
        return btns.length ? '<div class="dl-job-actions">' + btns.join("") + "</div>" : "";
    }

    function localSegmentFractions(pct, status) {
        var buckets = new Array(SEGMENTS).fill(0);
        if (status === "completed") return buckets.map(function () { return 1; });
        if (status === "cancelled") return buckets;
        var clamped = Math.max(0, Math.min(100, Number(pct) || 0));
        var filled = (clamped / 100) * SEGMENTS;
        for (var i = 0; i < SEGMENTS; i++) {
            buckets[i] = Math.max(0, Math.min(1, filled - i));
        }
        return buckets;
    }

    function jobHtml(job) {
        var pct = job.status === "cancelled" ? 0 : (job.status === "completed" ? 100 : (job.total > 0 ? Math.min(99.99, (job.downloaded / job.total) * 100) : (Number(job.percentage) || 0)));
        var segs = (job.ranges && job.ranges.length)
            ? segmentFractions(job.ranges, job.doneChunks || new Set(), job.total)
            : localSegmentFractions(pct, job.status);
        if (job.status === "completed") segs = segs.map(function () { return 1; });
        var segHtml = segs.map(function (f) {
            return '<i><b style="width:' + Math.round(f * 100) + '%"></b></i>';
        }).join("");
        var meta = [job.quality, job.modeLabel].filter(Boolean).join(" · ");
        return '<article class="dl-job is-' + job.status + '" id="dl-job-' + job.id + '">' +
            '<div class="dl-job-top">' +
            (job.poster ? '<img class="dl-job-poster" src="' + escapeHtml(job.poster) +
                '" alt="" referrerpolicy="no-referrer" onerror="this.style.display=\'none\'">' : "") +
            '<div class="dl-job-main"><div class="dl-job-title" title="' + escapeHtml(job.title) + '">' +
            escapeHtml(job.title) + '</div><div class="dl-job-meta">' + escapeHtml(meta) + "</div></div>" +
            '<span class="dl-job-state is-' + job.status + '" data-field="state">' +
            (STATE_LABELS[job.status] || job.status) + "</span></div>" +
            '<div class="dl-segments" role="progressbar" aria-valuemin="0" aria-valuemax="100" ' +
            'aria-valuenow="' + Math.round(pct) + '" aria-label="Download progress">' + segHtml + "</div>" +
            '<div class="dl-telemetry">' +
            '<span><b data-field="pct">' + pct.toFixed(1) + '%</b></span>' +
            '<span data-field="size">' + formatBytes(job.downloaded) +
            (job.total ? " / " + formatBytes(job.total) : "") + "</span>" +
            '<span data-field="speed">' + (job.speed > 0 ? formatBytes(job.speed) + "/s" : "—") + "</span>" +
            '<span>ETA <b data-field="eta">' + (job.eta != null ? formatDuration(job.eta) : "—") + "</b></span>" +
            '<span>Elapsed <b data-field="elapsed">' + formatDuration(job.elapsed) + "</b></span>" +
            "</div>" +
            pipelineStagesHtml(job) +
            (job.error ? '<p class="dl-job-error" role="alert">' + escapeHtml(job.error) + "</p>" : "") +
            actionsHtml(job) +
            "</article>";
    }

    function pipelineStagesHtml(job) {
        var stages = Array.isArray(job.pipelineStages) ? job.pipelineStages : [];
        if (!stages.length) return "";
        var items = stages.map(function (st) {
            var state = String(st.status || "queued").toLowerCase();
            var label = escapeHtml(st.name || ("Stage " + st.stage));
            var err = st.error ? ' <span class="dl-stage-err">— ' + escapeHtml(st.error) + "</span>" : "";
            return '<li class="dl-stage dl-stage-' + escapeHtml(state) + '">' +
                '<span class="dl-stage-dot" aria-hidden="true"></span>' +
                '<span class="dl-stage-name">' + st.stage + ". " + label + "</span>" +
                '<span class="dl-stage-state">' + escapeHtml(state) + "</span>" +
                err +
                "</li>";
        }).join("");
        return '<ul class="dl-pipeline-stages" aria-label="Pipeline status">' + items + "</ul>";
    }

    function render() {
        if (!jobs.length) {
            listEl.innerHTML = '<p class="dock-empty">No downloads yet. Start one from a movie page ' +
                "and its progress, speed and ETA will be tracked here, inside INFOJOY.</p>";
        } else {
            listEl.innerHTML = jobs.map(jobHtml).join("");
        }
        updateBadges();
    }

    /* Telemetry ticks update text in place so keyboard focus is never stolen. */
    function tick(job) {
        var el = document.getElementById("dl-job-" + job.id);
        if (!el) { render(); return; }
        var pct = job.status === "cancelled" ? 0 : (job.status === "completed" ? 100 : (job.total > 0 ? Math.min(99.99, (job.downloaded / job.total) * 100) : (Number(job.percentage) || 0)));
        function set(field, value) {
            var node = el.querySelector('[data-field="' + field + '"]');
            if (node && node.textContent !== value) node.textContent = value;
        }
        set("pct", pct.toFixed(1) + "%");
        set("size", formatBytes(job.downloaded) + (job.total ? " / " + formatBytes(job.total) : ""));
        set("speed", job.speed > 0 ? formatBytes(job.speed) + "/s" : "—");
        set("eta", job.eta != null ? formatDuration(job.eta) : "—");
        set("elapsed", formatDuration(job.elapsed));
        var segs = (job.ranges && job.ranges.length)
            ? segmentFractions(job.ranges, job.doneChunks || new Set(), job.total)
            : localSegmentFractions(pct, job.status);
        el.querySelectorAll(".dl-segments i b").forEach(function (bar, i) {
            bar.style.width = Math.round((segs[i] || 0) * 100) + "%";
        });
        var track = el.querySelector(".dl-segments");
        if (track) track.setAttribute("aria-valuenow", String(Math.round(pct)));
        notify(job);
    }

    function setStatus(job, status, error) {
        job.status = status;
        if (error !== undefined) job.error = error;
        if (status !== "downloading" && status !== "connecting") {
            job.speed = 0;
            if (status === "cancelled" || status === "failed" || status === "completed") {
                job.eta = 0;
            }
        }
        render();
        notify(job);
    }

    /* ---------- dock open/close ---------- */
    function openDock() { dock.classList.add("open"); dock.setAttribute("aria-hidden", "false"); }
    function closeDock() { dock.classList.remove("open"); dock.setAttribute("aria-hidden", "true"); }
    document.querySelectorAll("[data-open-downloads]").forEach(function (btn) {
        btn.addEventListener("click", function () {
            dock.classList.contains("open") ? closeDock() : openDock();
        });
    });
    var closeBtn = document.getElementById("downloadDockClose");
    if (closeBtn) closeBtn.addEventListener("click", closeDock);
    document.addEventListener("keydown", function (e) {
        if (e.key === "Escape" && dock.classList.contains("open")) closeDock();
    });
    window.addEventListener("beforeunload", function (e) {
        var webActive = jobs.some(function (j) {
            return j.mode === "web" && (j.status === "downloading" || j.status === "connecting");
        });
        if (webActive) { e.preventDefault(); e.returnValue = ""; }
    });

    /* ---------- queue ---------- */
    function pump() {
        while (runningCount() < MAX_CONCURRENT) {
            var next = jobs.find(function (j) { return j.status === "queued"; });
            if (!next) return;
            if (next.mode === "local") runLocal(next); else runWeb(next);
        }
    }
    function enqueue(opts) {
        var normTitle = String(opts.title || "Movie").trim().toLowerCase();
        var normQual = String(opts.quality || "").trim().toLowerCase();
        var normContentId = String(opts.contentId || "").trim().toLowerCase();
        var existing = jobs.find(function (j) {
            if (!isActive(j)) return false;
            if (opts.serverJobId && j.serverJobId === opts.serverJobId) return true;
            if (normContentId && j.contentId) {
                return j.contentId.toLowerCase() === normContentId &&
                    j.quality.trim().toLowerCase() === normQual;
            }
            return j.title.trim().toLowerCase() === normTitle &&
                j.quality.trim().toLowerCase() === normQual &&
                (opts.serverJobId ? j.serverJobId === opts.serverJobId : true);
        });
        if (existing) {
            openDock();
            notify(existing);
            return existing;
        }
        var job = {
            id: "job-" + (++seq), title: opts.title || "Movie", quality: opts.quality || "",
            contentType: opts.contentType || "movie", contentId: opts.contentId || "",
            poster: opts.poster || "", filename: opts.filename || "movie.mp4",
            mode: opts.mode === "local" ? "local" : "web",
            detailsToken: opts.detailsToken || "", directUrl: opts.directUrl || "",
            serverJobId: opts.serverJobId || "",
            status: "queued", downloaded: 0, total: 0, percentage: 0, speed: 0, eta: null, elapsed: 0,
            error: "", modeLabel: opts.mode === "local" ? "Turbo (this device)" : "In-website download",
            ranges: [], doneChunks: new Set(), parts: {}, writable: null, saveUrl: "",
            controllers: new Set(), samples: [], startedAt: 0, elapsedBase: 0,
            pollTimer: null, pollGen: 0, cancelRequested: false
        };
        jobs.unshift(job);
        render(); notify(job); openDock(); pump();
        return job;
    }

    /* ---------- web mode ---------- */
    function proxyUrl(job) {
        return job.detailsToken ? "/web_stream_chunk?t=" + encodeURIComponent(job.detailsToken) : "";
    }
    async function probeWeb(job) {
        var url = proxyUrl(job);
        if (url) {
            var resp = await fetch(url + "&probe=1", { cache: "no-store" });
            var data = await resp.json().catch(function () { return {}; });
            if (resp.ok && data.ok && data.supports_ranges && Number(data.total) > 0) {
                job.streamUrl = url; job.total = Number(data.total);
                job.modeLabel = "In-website download";
                return;
            }
            throw new Error(data.error ||
                "The download relay could not reach the media server. Search again for a fresh link, or use the direct link.");
        }
        if (!job.directUrl) throw new Error("Download link is missing. Search for the movie again.");
        var direct = await fetch(job.directUrl, {
            headers: { Range: "bytes=0-0" }, mode: "cors", credentials: "omit"
        }).catch(function () { return null; });
        if (direct && direct.status === 206) {
            var cr = direct.headers.get("Content-Range") || "";
            var total = parseInt(cr.slice(cr.lastIndexOf("/") + 1), 10);
            if (total > 0) { job.streamUrl = job.directUrl; job.total = total; job.direct = true; return; }
        }
        throw new Error("This media server blocks in-website progress tracking (CORS) and no relay " +
            "session is available. Use the direct link — that download will show in your browser instead.");
    }

    async function pickWritable(job) {
        if (job.writable || typeof window.showSaveFilePicker !== "function") return;
        try {
            var handle = await window.showSaveFilePicker({
                suggestedName: job.filename,
                types: [{ description: "MP4 Video", accept: { "video/mp4": [".mp4"] } }]
            });
            job.writable = await handle.createWritable();
            job.pickedName = handle.name;
        } catch (err) {
            if (err && err.name === "AbortError") throw err; // user cancelled the save dialog
            job.writable = null; // no transient activation (queued job) -> blob fallback
        }
    }

    function recordSpeed(job) {
        var now = performance.now();
        job.samples.push([now, job.downloaded]);
        while (job.samples.length > 2 && now - job.samples[0][0] > 2000) job.samples.shift();
        if (job.samples.length >= 2 && now - job.samples[0][0] >= 150) {
            job.speed = Math.max(0, (job.downloaded - job.samples[0][1]) /
                ((now - job.samples[0][0]) / 1000));
        }
        job.eta = job.speed > 0 && job.total > job.downloaded
            ? (job.total - job.downloaded) / job.speed : (job.total ? 0 : null);
        job.elapsed = job.elapsedBase + (now - job.startedAt) / 1000;
    }

    async function fetchChunk(job, idx) {
        var range = job.ranges[idx];
        var attempts = 0;
        while (true) {
            if (job.status !== "downloading") return false;
            var controller = new AbortController();
            job.controllers.add(controller);
            try {
                var resp = await fetch(job.streamUrl, {
                    headers: { Range: "bytes=" + range[0] + "-" + range[1] },
                    signal: controller.signal,
                    mode: job.direct ? "cors" : "same-origin",
                    credentials: job.direct ? "omit" : "same-origin",
                    cache: "no-store"
                });
                if (resp.status === 429 || resp.status === 502 || resp.status === 503 || resp.status === 504) {
                    var retryAfter = Math.min(30, parseInt(resp.headers.get("Retry-After") || "1", 10) || 1);
                    var busy = await resp.json().catch(function () { return {}; });
                    attempts++;
                    if (attempts >= 5) throw new Error(busy.error || "Server is busy. Please retry shortly.");
                    await new Promise(function (r) { setTimeout(r, retryAfter * 1000); });
                    continue;
                }
                if (resp.status !== 206) {
                    var data = await resp.json().catch(function () { return {}; });
                    throw new Error(data.error || ("Download failed (HTTP " + resp.status + ")."));
                }
                var buf = new Uint8Array(await resp.arrayBuffer());
                var expected = range[1] - range[0] + 1;
                if (buf.byteLength > expected) buf = buf.subarray(0, expected);
                if (buf.byteLength < expected) throw new Error("Incomplete chunk received.");
                if (job.writable) {
                    job.writeChain = (job.writeChain || Promise.resolve()).then(function () {
                        return job.writable.write({ type: "write", position: range[0], data: buf });
                    });
                    await job.writeChain;
                } else {
                    job.parts[idx] = buf;
                }
                job.doneChunks.add(idx);
                job.downloaded += buf.byteLength;
                recordSpeed(job); tick(job);
                return true;
            } catch (err) {
                if (job.status !== "downloading" || (err && err.name === "AbortError")) return false;
                attempts++;
                if (attempts >= 3) throw err;
                await new Promise(function (r) { setTimeout(r, 400 * attempts); });
            } finally {
                job.controllers.delete(controller);
            }
        }
    }

    async function runWeb(job) {
        setStatus(job, "connecting", "");
        job.startedAt = performance.now();
        try {
            if (!job.total) await probeWeb(job);
            if (!job.ranges.length) job.ranges = chunkRanges(job.total, CHUNK_BYTES);
            await pickWritable(job);
            if (!job.writable && job.total > MAX_BLOB_BYTES) {
                throw new Error("This file is " + formatBytes(job.total) + " — too large to hold in " +
                    "browser memory, and this browser did not offer a save location. Use Edge or Chrome, " +
                    "or the direct link (that download shows in your browser).");
            }
            setStatus(job, "downloading", "");
            job.startedAt = performance.now();
            var nextIdx = 0;
            var remaining = job.ranges.map(function (_, i) { return i; })
                .filter(function (i) { return !job.doneChunks.has(i); });
            async function worker() {
                while (job.status === "downloading") {
                    var pos = nextIdx++;
                    if (pos >= remaining.length) return;
                    await fetchChunk(job, remaining[pos]);
                }
            }
            await Promise.all(Array.from({ length: WORKERS_PER_JOB }, worker));
            if (job.status !== "downloading") return; // paused or cancelled mid-flight
            if (job.doneChunks.size < job.ranges.length) {
                throw new Error("Download stopped before all parts arrived. Retry to resume.");
            }
            job.elapsed = job.elapsedBase + (performance.now() - job.startedAt) / 1000;
            job.eta = 0;
            if (job.writable) {
                await job.writeChain;
                await job.writable.close();
                job.writable = null;
                job.modeLabel = "Saved to " + (job.pickedName || job.filename);
            } else {
                var parts = job.ranges.map(function (_, i) { return job.parts[i]; });
                job.parts = {};
                job.saveUrl = URL.createObjectURL(new Blob(parts, { type: "video/mp4" }));
                job.modeLabel = "Ready — save the file to finish";
            }
            job.downloaded = job.total;
            setStatus(job, "completed", "");
        } catch (err) {
            if (err && err.name === "AbortError" && job.status === "connecting") {
                setStatus(job, "cancelled", "Save dialog closed — nothing was downloaded.");
            } else if (job.status === "connecting" || job.status === "downloading") {
                job.elapsed = job.elapsedBase + (performance.now() - job.startedAt) / 1000;
                setStatus(job, "failed", err && err.message ? err.message : "Download failed.");
            }
        } finally {
            pump();
        }
    }

    /* ---------- local mode ---------- */
    function clientHeaders(extra) {
        var hdrs = Object.assign({}, extra || {});
        try {
            var uid = (window.InfojoyCatalog && window.InfojoyCatalog.getClientId && window.InfojoyCatalog.getClientId()) ||
                sessionStorage.getItem("infojoy_locked_uid") || "";
            if (uid) hdrs["X-Infojoy-Client-Id"] = uid;
        } catch (e) {}
        return hdrs;
    }
    async function postJson(url, body) {
        var resp = await fetch(url, {
            method: "POST", headers: clientHeaders({ "Content-Type": "application/json" }),
            body: JSON.stringify(body || {})
        });
        var data = await resp.json().catch(function () { return {}; });
        if (!resp.ok || data.success === false) {
            throw new Error(data.error || ("Request failed (HTTP " + resp.status + ")."));
        }
        return data;
    }
    function applyLocalStatus(job, data) {
        job.total = Math.round((Number(data.total) || 0) * 1024 * 1024);
        job.downloaded = Math.round((Number(data.downloaded) || 0) * 1024 * 1024);
        job.percentage = Number(data.percentage) || 0;
        job.speed = (Number(data.speed) || 0) * 1024 * 1024;
        job.modeLabel = data.mode || "Turbo (this device)";
        if (data.content_type) job.contentType = data.content_type;
        if (data.content_id) job.contentId = data.content_id;
        if (Array.isArray(data.pipeline_stages)) {
            job.pipelineStages = data.pipeline_stages;
            var hostEl = document.getElementById("dl-job-" + job.id);
            if (hostEl) {
                var listNode = hostEl.querySelector(".dl-pipeline-stages");
                var html = pipelineStagesHtml(job);
                if (listNode && html) {
                    listNode.outerHTML = html;
                } else if (!listNode && html) {
                    render();
                }
            }
        }
        if (data.failed_stage != null) job.failedStage = data.failed_stage;
        var etaParts = String(data.eta || "").split(":").map(Number);
        job.eta = etaParts.length && etaParts.every(isFinite)
            ? etaParts.reduce(function (acc, n) { return acc * 60 + n; }, 0) : null;
        var elParts = String(data.elapsed || "").split(":").map(Number);
        if (elParts.length && elParts.every(isFinite)) {
            job.elapsed = elParts.reduce(function (acc, n) { return acc * 60 + n; }, 0);
        }
        if (data.file_basename) job.saveUrl = "/download_file/" + encodeURIComponent(data.file_basename);
        var status = String(data.status || "").toLowerCase();
        if (status === "completed" || data.completed) { setStatus(job, "completed", ""); return "done"; }
        if (status === "cancelled" || data.cancelled) {
            if (job.pauseRequested) { job.pauseRequested = false; setStatus(job, "paused", ""); }
            else {
                job.downloaded = 0; job.speed = 0; job.eta = 0; job.cancelRequested = false;
                setStatus(job, "cancelled", "");
            }
            return "done";
        }
        if (status === "cancelling") {
            job.speed = 0; job.eta = 0;
            if (job.status !== "cancelling") setStatus(job, "cancelling", ""); else tick(job);
            return "active";
        }
        if (status === "finalizing") {
            if (job.status !== "finalizing") setStatus(job, "finalizing", ""); else tick(job);
            return "active";
        }
        if (status === "queued" || status === "starting") {
            if (job.status !== "queued") setStatus(job, "queued", ""); else tick(job);
            return "active";
        }
        if (status === "resolving") {
            if (job.status !== "resolving") setStatus(job, "resolving", ""); else tick(job);
            return "active";
        }
        if (status === "validating") {
            if (job.status !== "validating") setStatus(job, "validating", ""); else tick(job);
            return "active";
        }
        if (status === "paused") {
            if (job.status !== "paused") setStatus(job, "paused", ""); else tick(job);
            return "done";
        }
        if (status === "error" || status === "failed" || status === "expired") {
            var errMsg = data.error || data.message || "Download failed.";
            if (data.error_code) {
                job.errorCode = String(data.error_code);
            }
            setStatus(job, "failed", errMsg);
            return "done";
        }
        if (job.status !== "downloading") setStatus(job, "downloading", ""); else tick(job);
        return "active";
    }
    async function pollLocal(job, expectedGen) {
        if (expectedGen !== undefined && expectedGen !== job.pollGen) return;
        if (["queued", "resolving", "validating", "downloading", "connecting", "cancelling", "finalizing"].indexOf(job.status) === -1) return;
        var myGen = expectedGen !== undefined ? expectedGen : job.pollGen;
        if (job.pollController) {
            try { job.pollController.abort(); } catch (e) {}
        }
        var controller = typeof AbortController === "function" ? new AbortController() : null;
        job.pollController = controller;
        try {
            var url = "/download_status" + (job.serverJobId
                ? "?job_id=" + encodeURIComponent(job.serverJobId) : "");
            var resp = await fetch(url, {
                cache: "no-store",
                headers: clientHeaders(),
                signal: controller ? controller.signal : undefined
            });
            if (myGen !== job.pollGen) return;
            var data = await resp.json().catch(function () { return {}; });
            if (!resp.ok) throw new Error(data.error || "Download job expired. Start again.");
            job.pollFailures = 0;
            if (applyLocalStatus(job, data) === "active") {
                var interval = job.status === "cancelling" ? 350 : (document.hidden ? 4000 : 1000);
                job.pollTimer = setTimeout(function () { pollLocal(job, myGen); }, interval);
            } else { pump(); }
        } catch (err) {
            if (err && err.name === "AbortError") return;
            if (myGen !== job.pollGen) return;
            job.pollFailures = (job.pollFailures || 0) + 1;
            if (job.pollFailures >= 5) {
                setStatus(job, "failed", err.message || "Lost connection to the download service.");
                pump();
            } else {
                var backoffMs = Math.min(15000, 1000 * Math.pow(2, job.pollFailures - 1));
                job.pollTimer = setTimeout(function () { pollLocal(job, myGen); }, backoffMs);
            }
        } finally {
            if (job.pollController === controller) job.pollController = null;
        }
    }
    async function runLocal(job) {
        setStatus(job, "connecting", "");
        try {
            if (!job.serverJobId) {
                var resp = await fetch("/start_download", {
                    method: "POST", headers: clientHeaders({ "Content-Type": "application/json" }),
                    body: JSON.stringify({ details_token: job.detailsToken })
                });
                var data = await resp.json().catch(function () { return {}; });
                if (data && data.vercel_mode) {
                    job.mode = "web";
                    return runWeb(job);
                }
                if (!resp.ok || data.success === false) {
                    throw new Error(data.error || ("Request failed (HTTP " + resp.status + ")."));
                }
                job.serverJobId = data.job_id || "";
                job.downloadId = data.download_id || "";
                job.sessionUrl = data.session_url || "";
            }
            setStatus(job, "downloading", "");
            pollLocal(job);
        } catch (err) {
            setStatus(job, "failed", err.message);
            pump();
        }
    }

    /* ---------- controls ---------- */
    function abortInFlight(job) {
        job.controllers.forEach(function (c) { try { c.abort(); } catch (e) { /* already done */ } });
        job.controllers.clear();
    }
    async function pauseJob(job) {
        if (job.mode === "web") {
            job.elapsedBase = job.elapsed;
            setStatus(job, "paused", "");
            abortInFlight(job);
            pump();
        } else {
            job.pauseRequested = true;
            try { await postJson("/cancel_download", { job_id: job.serverJobId }); }
            catch (err) { job.pauseRequested = false; setStatus(job, "failed", err.message); }
        }
    }
    async function cancelJob(job) {
        if (!job) return;
        if (job.pollTimer) { clearTimeout(job.pollTimer); job.pollTimer = null; }
        job.pollGen = (job.pollGen || 0) + 1;
        job.speed = 0;
        job.eta = 0;

        if (job.mode === "web") {
            setStatus(job, "cancelled", "");
            abortInFlight(job);
            if (job.writable) { try { await job.writable.abort(); } catch (e) { /* ignore */ } job.writable = null; }
            job.parts = {}; job.doneChunks.clear(); job.downloaded = 0; job.ranges = []; job.total = 0;
            render(); pump();
        } else if (job.status === "queued" || job.status === "paused" || !job.serverJobId) {
            job.downloaded = 0;
            setStatus(job, "cancelled", ""); pump();
        } else if (job.status === "completed" || job.status === "cancelled") {
            return;
        } else {
            job.cancelRequested = true;
            setStatus(job, "cancelling", "");
            try {
                var data = await postJson("/cancel_download", { job_id: job.serverJobId });
                if (data.already_cancelled || data.status === "cancelled") {
                    job.downloaded = 0; job.cancelRequested = false;
                    setStatus(job, "cancelled", ""); pump();
                } else {
                    pollLocal(job, job.pollGen);
                }
            } catch (err) {
                job.cancelRequested = false;
                if (String(err.message || "").toLowerCase().indexOf("completed") !== -1) {
                    pollLocal(job, job.pollGen);
                } else {
                    setStatus(job, "failed", err.message);
                }
            }
        }
    }
    async function resumeJob(job) {
        if (job.mode === "local" && job.serverJobId) {
            setStatus(job, "connecting", "");
            try {
                var data = await postJson("/retry_download", { job_id: job.serverJobId });
                job.serverJobId = data.job_id || job.serverJobId;
                setStatus(job, "downloading", "");
                pollLocal(job);
            } catch (err) { setStatus(job, "failed", err.message); pump(); }
            return;
        }
        job.status = "queued"; render(); notify(job); pump();
    }
    listEl.addEventListener("click", function (event) {
        var btn = event.target.closest("[data-action]");
        if (!btn) return;
        var job = jobs.find(function (j) { return j.id === btn.dataset.job; });
        if (!job) return;
        var action = btn.dataset.action;
        if (action === "pause") pauseJob(job);
        else if (action === "cancel") cancelJob(job);
        else if (action === "resume" || action === "retry") resumeJob(job);
        else if (action === "remove") {
            if (job.saveUrl && job.saveUrl.indexOf("blob:") === 0) URL.revokeObjectURL(job.saveUrl);
            jobs = jobs.filter(function (j) { return j !== job; });
            render(); notify(job);
        }
    });

    /* Elapsed clock only runs while at least one web download is active. */
    var elapsedTimer = null;
    function syncElapsedTimer() {
        var needsTimer = jobs.some(function (j) {
            return j.status === "downloading" && j.mode === "web";
        });
        if (needsTimer && !elapsedTimer) {
            elapsedTimer = setInterval(function () {
                var anyActive = false;
                jobs.forEach(function (job) {
                    if (job.status === "downloading" && job.mode === "web") {
                        anyActive = true;
                        job.elapsed = job.elapsedBase + (performance.now() - job.startedAt) / 1000;
                        tick(job);
                    }
                });
                if (!anyActive) syncElapsedTimer();
            }, 500);
        } else if (!needsTimer && elapsedTimer) {
            clearInterval(elapsedTimer);
            elapsedTimer = null;
        }
    }

    render();
    window.InfojoyDownloads = {
        enqueue: enqueue,
        open: openDock,
        close: closeDock,
        cancel: function (jobId) {
            var job = jobs.find(function (j) { return j.id === jobId; });
            if (job) return cancelJob(job);
        },
        pause: function (jobId) {
            var job = jobs.find(function (j) { return j.id === jobId; });
            if (job) return pauseJob(job);
        },
        resume: function (jobId) {
            var job = jobs.find(function (j) { return j.id === jobId; });
            if (job) return resumeJob(job);
        },
        onUpdate: function (fn) { listeners.push(fn); },
        jobs: function () { return jobs.slice(); }
    };
})();
