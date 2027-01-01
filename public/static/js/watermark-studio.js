/* INFOJOY Watermark Remover Studio — Interactive Multi-Region Frame Editor + Dual Engine */
(function () {
    "use strict";

    var boot = window.INFOJOY_WM_BOOT || {};
    var video = document.getElementById("wmVideo");
    var previewCanvas = document.getElementById("wmPreviewCanvas");
    var overlayCanvas = document.getElementById("wmOverlayCanvas");
    var stageWrap = document.getElementById("wmStageWrap");
    var placeholder = document.getElementById("wmPlaceholder");

    if (!video || !previewCanvas || !overlayCanvas || !stageWrap) return;

    var previewCtx = previewCanvas.getContext("2d", { willReadFrequently: true });
    var overlayCtx = overlayCanvas.getContext("2d");

    var playPauseBtn = document.getElementById("wmPlayPauseBtn");
    var seekSlider = document.getElementById("wmSeekSlider");
    var timeDisplay = document.getElementById("wmTimeDisplay");
    var livePreviewToggle = document.getElementById("wmLivePreviewToggle");
    var resolutionLabel = document.getElementById("wmResolutionLabel");
    var clearRegionsBtn = document.getElementById("wmClearRegionsBtn");

    var dropzone = document.getElementById("wmDropzone");
    var fileInput = document.getElementById("wmFileInput");
    var savedSelect = document.getElementById("wmSavedSelect");
    var loadDemoBtn = document.getElementById("wmLoadDemoBtn");
    var regionsList = document.getElementById("wmRegionsList");
    var regionCountEl = document.getElementById("wmRegionCount");
    var modeSelect = document.getElementById("wmModeSelect");
    var strengthRange = document.getElementById("wmStrengthRange");
    var strengthVal = document.getElementById("wmStrengthVal");
    var engineSelect = document.getElementById("wmEngineSelect");
    var authCheckbox = document.getElementById("wmAuthCheckbox");
    var processBtn = document.getElementById("wmProcessBtn");
    var cancelBtn = document.getElementById("wmCancelBtn");
    var progressBox = document.getElementById("wmProgressBox");
    var progressLabel = document.getElementById("wmProgressLabel");
    var progressPct = document.getElementById("wmProgressPct");
    var progressBar = document.getElementById("wmProgressBar");
    var feedbackEl = document.getElementById("wmFeedback");
    var resultPanel = document.getElementById("wmResultPanel");
    var resultVideo = document.getElementById("wmResultVideo");
    var downloadOutputBtn = document.getElementById("wmDownloadOutputBtn");
    var jobsListEl = document.getElementById("wmJobsList");
    var refreshJobsBtn = document.getElementById("wmRefreshJobsBtn");

    var regions = [];
    var selectedIdx = -1;
    var localFileObj = null;
    var localObjectUrl = "";
    var sourceSavedName = "";
    var sourceDisplayName = "video";
    var resultObjectUrl = "";
    var dragState = null;
    var exportAbort = null;
    var activeServerJobId = "";
    var pollTimer = null;
    var rafPreviewId = 0;

    function clientHeaders(extra) {
        var hdrs = Object.assign({}, extra || {});
        try {
            var uid = (window.InfojoyCatalog && window.InfojoyCatalog.getClientId && window.InfojoyCatalog.getClientId()) ||
                sessionStorage.getItem("infojoy_locked_uid") || "";
            if (uid) hdrs["X-Infojoy-Client-Id"] = uid;
        } catch (e) {}
        return hdrs;
    }

    function escapeHtml(str) {
        return String(str == null ? "" : str)
            .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
    }

    function fmtTime(sec) {
        sec = Math.max(0, Math.floor(Number(sec) || 0));
        var m = Math.floor(sec / 60);
        var s = sec % 60;
        return String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
    }

    function setFeedback(msg, isError) {
        if (!feedbackEl) return;
        if (!msg) {
            feedbackEl.hidden = true;
            feedbackEl.textContent = "";
            return;
        }
        feedbackEl.hidden = false;
        feedbackEl.style.color = isError === false ? "#6EE7B7" : "#FCA5A5";
        feedbackEl.textContent = msg;
    }

    function setProgress(pct, label) {
        if (!progressBox) return;
        progressBox.hidden = false;
        var p = Math.max(0, Math.min(100, Number(pct) || 0));
        if (progressPct) progressPct.textContent = p.toFixed(0) + "%";
        if (progressBar) progressBar.style.width = p + "%";
        if (progressLabel && label) progressLabel.textContent = label;
    }

    function hideProgress() {
        if (progressBox) progressBox.hidden = true;
    }

    function hasVideoLoaded() {
        return Boolean(video.videoWidth > 0 && video.videoHeight > 0);
    }

    /* Compute the exact letterboxed rectangle of the video inside the stage */
    function getVideoRect() {
        var cw = overlayCanvas.width || 1;
        var ch = overlayCanvas.height || 1;
        var vw = video.videoWidth || 16;
        var vh = video.videoHeight || 9;
        var scale = Math.min(cw / vw, ch / vh);
        var dw = vw * scale;
        var dh = vh * scale;
        var ox = (cw - dw) / 2;
        var oy = (ch - dh) / 2;
        return { ox: ox, oy: oy, dw: dw, dh: dh, vw: vw, vh: vh, scale: scale };
    }

    function syncOverlaySize() {
        var rect = stageWrap.getBoundingClientRect();
        var w = Math.max(1, Math.round(rect.width));
        var h = Math.max(1, Math.round(rect.height));
        if (overlayCanvas.width !== w || overlayCanvas.height !== h) {
            overlayCanvas.width = w;
            overlayCanvas.height = h;
        }
        drawOverlay();
    }

    function clampRegion(r) {
        var vw = video.videoWidth || 1280;
        var vh = video.videoHeight || 720;
        var x = Math.max(1, Math.min(Math.round(r.x), vw - 5));
        var y = Math.max(1, Math.min(Math.round(r.y), vh - 5));
        var width = Math.max(4, Math.min(Math.round(r.width), vw - x - 1));
        var height = Math.max(4, Math.min(Math.round(r.height), vh - y - 1));
        return { x: x, y: y, width: width, height: height };
    }

    /* ---------- Pixel-Level Watermark Removal Engine ---------- */
    function applyDelogoToImageData(imgData, width, height, boxList, mode, strength) {
        var data = imgData.data;
        var feather = Math.max(1, Math.min(12, Math.round(strength)));

        for (var b = 0; b < boxList.length; b++) {
            var r = boxList[b];
            var rx = Math.max(1, Math.min(width - 3, Math.round(r.x)));
            var ry = Math.max(1, Math.min(height - 3, Math.round(r.y)));
            var rw = Math.max(2, Math.min(width - rx - 1, Math.round(r.width)));
            var rh = Math.max(2, Math.min(height - ry - 1, Math.round(r.height)));

            if (mode === "patch_clone") {
                // Sample clean patch immediately above (or below if near top edge)
                var srcAbove = ry >= rh + 2;
                var srcYStart = srcAbove ? (ry - rh - 1) : (ry + rh + 1);
                if (srcYStart >= 0 && srcYStart + rh <= height) {
                    var copy = new Uint8ClampedArray(rw * rh * 4);
                    for (var py = 0; py < rh; py++) {
                        // Mirror vertically so edge gradient aligns seamlessly at the seam
                        var sy = srcAbove ? (ry - 1 - py) : (ry + rh + py);
                        sy = Math.max(0, Math.min(height - 1, sy));
                        for (var px = 0; px < rw; px++) {
                            var sx = rx + px;
                            var si = (sy * width + sx) * 4;
                            var ci = (py * rw + px) * 4;
                            copy[ci] = data[si];
                            copy[ci + 1] = data[si + 1];
                            copy[ci + 2] = data[si + 2];
                            copy[ci + 3] = 255;
                        }
                    }
                    for (var py2 = 0; py2 < rh; py2++) {
                        for (var px2 = 0; px2 < rw; px2++) {
                            var edgeDist = Math.min(px2, rw - 1 - px2, py2, rh - 1 - py2);
                            var alpha = edgeDist < feather ? (edgeDist + 1) / (feather + 1) : 1;
                            var di = ((ry + py2) * width + (rx + px2)) * 4;
                            var ci2 = (py2 * rw + px2) * 4;
                            data[di] = Math.round(data[di] * (1 - alpha) + copy[ci2] * alpha);
                            data[di + 1] = Math.round(data[di + 1] * (1 - alpha) + copy[ci2 + 1] * alpha);
                            data[di + 2] = Math.round(data[di + 2] * (1 - alpha) + copy[ci2 + 2] * alpha);
                        }
                    }
                    continue;
                }
            }

            if (mode === "delogo" || mode === "smooth_blur") {
                // Sample clean border ring (average of 2px outside each edge for stability)
                var topY = Math.max(0, ry - 1);
                var topY2 = Math.max(0, ry - 2);
                var botY = Math.min(height - 1, ry + rh);
                var botY2 = Math.min(height - 1, ry + rh + 1);
                var leftX = Math.max(0, rx - 1);
                var leftX2 = Math.max(0, rx - 2);
                var rightX = Math.min(width - 1, rx + rw);
                var rightX2 = Math.min(width - 1, rx + rw + 1);

                var buf = new Uint8ClampedArray(rw * rh * 4);

                for (var y = 0; y < rh; y++) {
                    var v = (y + 1) / (rh + 1);
                    var wT = 1 / (v * v + 0.002);
                    var wB = 1 / ((1 - v) * (1 - v) + 0.002);

                    var lIdx1 = ((ry + y) * width + leftX) * 4;
                    var lIdx2 = ((ry + y) * width + leftX2) * 4;
                    var rIdx1 = ((ry + y) * width + rightX) * 4;
                    var rIdx2 = ((ry + y) * width + rightX2) * 4;

                    var lR = (data[lIdx1] + data[lIdx2]) * 0.5;
                    var lG = (data[lIdx1 + 1] + data[lIdx2 + 1]) * 0.5;
                    var lB = (data[lIdx1 + 2] + data[lIdx2 + 2]) * 0.5;
                    var rR = (data[rIdx1] + data[rIdx2]) * 0.5;
                    var rG = (data[rIdx1 + 1] + data[rIdx2 + 1]) * 0.5;
                    var rB = (data[rIdx1 + 2] + data[rIdx2 + 2]) * 0.5;

                    for (var x = 0; x < rw; x++) {
                        var u = (x + 1) / (rw + 1);
                        var wL = 1 / (u * u + 0.002);
                        var wR = 1 / ((1 - u) * (1 - u) + 0.002);

                        var tIdx1 = (topY * width + (rx + x)) * 4;
                        var tIdx2 = (topY2 * width + (rx + x)) * 4;
                        var bIdx1 = (botY * width + (rx + x)) * 4;
                        var bIdx2 = (botY2 * width + (rx + x)) * 4;

                        var tR = (data[tIdx1] + data[tIdx2]) * 0.5;
                        var tG = (data[tIdx1 + 1] + data[tIdx2 + 1]) * 0.5;
                        var tB = (data[tIdx1 + 2] + data[tIdx2 + 2]) * 0.5;
                        var bR = (data[bIdx1] + data[bIdx2]) * 0.5;
                        var bG = (data[bIdx1 + 1] + data[bIdx2 + 1]) * 0.5;
                        var bB = (data[bIdx1 + 2] + data[bIdx2 + 2]) * 0.5;

                        var wSum = wL + wR + wT + wB;
                        var outR = (lR * wL + rR * wR + tR * wT + bR * wB) / wSum;
                        var outG = (lG * wL + rG * wR + tG * wT + bG * wB) / wSum;
                        var outB = (lB * wL + rB * wR + tB * wT + bB * wB) / wSum;

                        var bi = (y * rw + x) * 4;
                        buf[bi] = outR;
                        buf[bi + 1] = outG;
                        buf[bi + 2] = outB;
                        buf[bi + 3] = 255;
                    }
                }

                // Write interpolated pixels back with optional feather blend
                for (var y2 = 0; y2 < rh; y2++) {
                    for (var x2 = 0; x2 < rw; x2++) {
                        var dist = Math.min(x2, rw - 1 - x2, y2, rh - 1 - y2);
                        var blend = dist < feather ? (dist + 1) / (feather + 1) : 1;
                        var dstIdx = ((ry + y2) * width + (rx + x2)) * 4;
                        var srcIdx = (y2 * rw + x2) * 4;
                        data[dstIdx] = Math.round(data[dstIdx] * (1 - blend) + buf[srcIdx] * blend);
                        data[dstIdx + 1] = Math.round(data[dstIdx + 1] * (1 - blend) + buf[srcIdx + 1] * blend);
                        data[dstIdx + 2] = Math.round(data[dstIdx + 2] * (1 - blend) + buf[srcIdx + 2] * blend);
                    }
                }
            }

            if (mode === "box_blur" || mode === "smooth_blur") {
                var radius = mode === "box_blur" ? Math.max(3, strength + 2) : Math.max(1, Math.floor(strength / 2));
                var passes = mode === "box_blur" ? 2 : 1;
                var tmp = new Uint8ClampedArray(rw * rh * 4);
                for (var p = 0; p < passes; p++) {
                    // Horizontal pass
                    for (var hy = 0; hy < rh; hy++) {
                        for (var hx = 0; hx < rw; hx++) {
                            var rSum = 0, gSum = 0, bSum = 0, cnt = 0;
                            for (var dx = -radius; dx <= radius; dx++) {
                                var sx2 = Math.max(0, Math.min(width - 1, rx + hx + dx));
                                var idxH = ((ry + hy) * width + sx2) * 4;
                                rSum += data[idxH];
                                gSum += data[idxH + 1];
                                bSum += data[idxH + 2];
                                cnt++;
                            }
                            var ti = (hy * rw + hx) * 4;
                            tmp[ti] = rSum / cnt;
                            tmp[ti + 1] = gSum / cnt;
                            tmp[ti + 2] = bSum / cnt;
                            tmp[ti + 3] = 255;
                        }
                    }
                    // Vertical pass
                    for (var vy = 0; vy < rh; vy++) {
                        for (var vx = 0; vx < rw; vx++) {
                            var rSum2 = 0, gSum2 = 0, bSum2 = 0, cnt2 = 0;
                            for (var dy = -radius; dy <= radius; dy++) {
                                var sy2 = Math.max(0, Math.min(rh - 1, vy + dy));
                                var ti2 = (sy2 * rw + vx) * 4;
                                rSum2 += tmp[ti2];
                                gSum2 += tmp[ti2 + 1];
                                bSum2 += tmp[ti2 + 2];
                                cnt2++;
                            }
                            var di2 = ((ry + vy) * width + (rx + vx)) * 4;
                            var eDist = Math.min(vx, rw - 1 - vx, vy, rh - 1 - vy);
                            var fAlpha = eDist < feather ? (eDist + 1) / (feather + 1) : 1;
                            data[di2] = Math.round(data[di2] * (1 - fAlpha) + (rSum2 / cnt2) * fAlpha);
                            data[di2 + 1] = Math.round(data[di2 + 1] * (1 - fAlpha) + (gSum2 / cnt2) * fAlpha);
                            data[di2 + 2] = Math.round(data[di2 + 2] * (1 - fAlpha) + (bSum2 / cnt2) * fAlpha);
                        }
                    }
                }
            }
        }
    }

    function applyWatermarkRemovalToCanvas(ctx, vw, vh, boxList, mode, strength) {
        var pad = 4;
        for (var b = 0; b < boxList.length; b++) {
            var r = boxList[b];
            var rx = Math.max(1, Math.min(vw - 3, Math.round(r.x)));
            var ry = Math.max(1, Math.min(vh - 3, Math.round(r.y)));
            var rw = Math.max(2, Math.min(vw - rx - 1, Math.round(r.width)));
            var rh = Math.max(2, Math.min(vh - ry - 1, Math.round(r.height)));

            // Expand read sub-rect slightly (and upwards/downwards for patch_clone)
            var extraTop = mode === "patch_clone" ? (rh + 4) : pad;
            var extraBot = mode === "patch_clone" ? (rh + 4) : pad;
            var sx = Math.max(0, rx - pad);
            var sy = Math.max(0, ry - extraTop);
            var ex = Math.min(vw, rx + rw + pad);
            var ey = Math.min(vh, ry + rh + extraBot);
            var subW = ex - sx;
            var subH = ey - sy;
            if (subW <= 0 || subH <= 0) continue;

            var imgData = ctx.getImageData(sx, sy, subW, subH);
            var localBox = [{ x: rx - sx, y: ry - sy, width: rw, height: rh }];
            applyDelogoToImageData(imgData, subW, subH, localBox, mode, strength);
            ctx.putImageData(imgData, sx, sy);
        }
    }

    function renderPreviewFrame() {
        if (!hasVideoLoaded()) return;
        var liveOn = livePreviewToggle && livePreviewToggle.checked && regions.length > 0;
        previewCanvas.hidden = !liveOn;
        if (!liveOn) return;

        var vw = video.videoWidth;
        var vh = video.videoHeight;
        if (previewCanvas.width !== vw || previewCanvas.height !== vh) {
            previewCanvas.width = vw;
            previewCanvas.height = vh;
        }
        previewCtx.drawImage(video, 0, 0, vw, vh);
        try {
            var mode = modeSelect ? modeSelect.value : "delogo";
            var strength = strengthRange ? Number(strengthRange.value) : 6;
            applyWatermarkRemovalToCanvas(previewCtx, vw, vh, regions, mode, strength);
        } catch (err) {
            // Tainted cross-origin frame fallback: keep overlay visible
        }
    }

    function previewLoop() {
        renderPreviewFrame();
        if (!video.paused && !video.ended) {
            rafPreviewId = requestAnimationFrame(previewLoop);
        } else {
            rafPreviewId = 0;
        }
    }

    function drawOverlay() {
        var cw = overlayCanvas.width;
        var ch = overlayCanvas.height;
        overlayCtx.clearRect(0, 0, cw, ch);
        if (!hasVideoLoaded()) return;

        var rect = getVideoRect();
        regions.forEach(function (r, idx) {
            var sx = rect.ox + r.x * rect.scale;
            var sy = rect.oy + r.y * rect.scale;
            var sw = r.width * rect.scale;
            var sh = r.height * rect.scale;
            var isSel = idx === selectedIdx;

            overlayCtx.save();
            overlayCtx.strokeStyle = isSel ? "#00D4FF" : "#8B5CF6";
            overlayCtx.lineWidth = isSel ? 2.5 : 2;
            overlayCtx.fillStyle = isSel ? "rgba(0, 212, 255, 0.12)" : "rgba(139, 92, 246, 0.12)";
            overlayCtx.fillRect(sx, sy, sw, sh);
            overlayCtx.strokeRect(sx, sy, sw, sh);

            // Label chip
            overlayCtx.fillStyle = isSel ? "#00D4FF" : "#8B5CF6";
            overlayCtx.fillRect(sx, Math.max(0, sy - 18), 26, 18);
            overlayCtx.fillStyle = "#070910";
            overlayCtx.font = "bold 11px JetBrains Mono, monospace";
            overlayCtx.fillText("#" + (idx + 1), sx + 4, Math.max(13, sy - 5));

            // Resize handle bottom-right
            overlayCtx.fillStyle = "#FFFFFF";
            overlayCtx.strokeStyle = isSel ? "#00D4FF" : "#8B5CF6";
            overlayCtx.fillRect(sx + sw - 5, sy + sh - 5, 10, 10);
            overlayCtx.strokeRect(sx + sw - 5, sy + sh - 5, 10, 10);
            overlayCtx.restore();
        });
    }

    function renderRegionsList() {
        if (regionCountEl) regionCountEl.textContent = String(regions.length);
        if (!regionsList) return;
        if (!regions.length) {
            regionsList.innerHTML = '<p style="font-size:12px; color:var(--text-muted);">No regions marked yet. Draw a box over the watermark or click a preset.</p>';
            return;
        }
        regionsList.innerHTML = regions.map(function (r, idx) {
            return '<div class="wm-region-row ' + (idx === selectedIdx ? "is-selected" : "") + '" data-idx="' + idx + '">' +
                '<div class="wm-region-field"><span>X</span><input type="number" min="1" data-coord="x" value="' + r.x + '"></div>' +
                '<div class="wm-region-field"><span>Y</span><input type="number" min="1" data-coord="y" value="' + r.y + '"></div>' +
                '<div class="wm-region-field"><span>W</span><input type="number" min="4" data-coord="width" value="' + r.width + '"></div>' +
                '<div class="wm-region-field"><span>H</span><input type="number" min="4" data-coord="height" value="' + r.height + '"></div>' +
                '<button type="button" class="icon-btn" data-del-region="' + idx + '" aria-label="Delete region" style="width:30px; height:30px;">&times;</button>' +
                "</div>";
        }).join("");
    }

    function refreshAllVisuals() {
        drawOverlay();
        renderRegionsList();
        renderPreviewFrame();
    }

    /* ---------- Mouse / Pointer Drawing & Dragging ---------- */
    function canvasPoint(evt) {
        var rect = overlayCanvas.getBoundingClientRect();
        return {
            cx: evt.clientX - rect.left,
            cy: evt.clientY - rect.top
        };
    }

    overlayCanvas.addEventListener("pointerdown", function (evt) {
        if (!hasVideoLoaded()) return;
        evt.preventDefault();
        overlayCanvas.setPointerCapture(evt.pointerId);
        var pt = canvasPoint(evt);
        var vRect = getVideoRect();

        // Check resize handle or move on existing regions (top-most first)
        for (var i = regions.length - 1; i >= 0; i--) {
            var r = regions[i];
            var sx = vRect.ox + r.x * vRect.scale;
            var sy = vRect.oy + r.y * vRect.scale;
            var sw = r.width * vRect.scale;
            var sh = r.height * vRect.scale;
            if (Math.abs(pt.cx - (sx + sw)) <= 10 && Math.abs(pt.cy - (sy + sh)) <= 10) {
                selectedIdx = i;
                dragState = { type: "resize", idx: i, startX: pt.cx, startY: pt.cy, orig: Object.assign({}, r) };
                refreshAllVisuals();
                return;
            }
            if (pt.cx >= sx && pt.cx <= sx + sw && pt.cy >= sy && pt.cy <= sy + sh) {
                selectedIdx = i;
                dragState = { type: "move", idx: i, startX: pt.cx, startY: pt.cy, orig: Object.assign({}, r) };
                refreshAllVisuals();
                return;
            }
        }

        // Start drawing new box
        var vx = (pt.cx - vRect.ox) / vRect.scale;
        var vy = (pt.cy - vRect.oy) / vRect.scale;
        if (vx < 0 || vy < 0 || vx > vRect.vw || vy > vRect.vh) return;
        var newRegion = clampRegion({ x: vx, y: vy, width: 12, height: 12 });
        regions.push(newRegion);
        selectedIdx = regions.length - 1;
        dragState = { type: "draw", idx: selectedIdx, anchorVx: vx, anchorVy: vy };
        refreshAllVisuals();
    });

    overlayCanvas.addEventListener("pointermove", function (evt) {
        if (!dragState || !hasVideoLoaded()) return;
        var pt = canvasPoint(evt);
        var vRect = getVideoRect();
        var r = regions[dragState.idx];
        if (!r) return;

        if (dragState.type === "draw") {
            var curVx = Math.max(1, Math.min(vRect.vw - 1, (pt.cx - vRect.ox) / vRect.scale));
            var curVy = Math.max(1, Math.min(vRect.vh - 1, (pt.cy - vRect.oy) / vRect.scale));
            var x = Math.min(dragState.anchorVx, curVx);
            var y = Math.min(dragState.anchorVy, curVy);
            var w = Math.max(8, Math.abs(curVx - dragState.anchorVx));
            var h = Math.max(8, Math.abs(curVy - dragState.anchorVy));
            regions[dragState.idx] = clampRegion({ x: x, y: y, width: w, height: h });
        } else if (dragState.type === "move") {
            var dx = (pt.cx - dragState.startX) / vRect.scale;
            var dy = (pt.cy - dragState.startY) / vRect.scale;
            var nx = Math.max(1, Math.min(vRect.vw - dragState.orig.width - 1, dragState.orig.x + dx));
            var ny = Math.max(1, Math.min(vRect.vh - dragState.orig.height - 1, dragState.orig.y + dy));
            regions[dragState.idx] = clampRegion({
                x: nx, y: ny, width: dragState.orig.width, height: dragState.orig.height
            });
        } else if (dragState.type === "resize") {
            var dw = (pt.cx - dragState.startX) / vRect.scale;
            var dh = (pt.cy - dragState.startY) / vRect.scale;
            regions[dragState.idx] = clampRegion({
                x: dragState.orig.x,
                y: dragState.orig.y,
                width: Math.max(12, dragState.orig.width + dw),
                height: Math.max(12, dragState.orig.height + dh)
            });
        }
        refreshAllVisuals();
    });

    overlayCanvas.addEventListener("pointerup", function () {
        if (dragState) {
            dragState = null;
            refreshAllVisuals();
        }
    });

    if (regionsList) {
        regionsList.addEventListener("input", function (evt) {
            var row = evt.target.closest(".wm-region-row");
            if (!row) return;
            var idx = Number(row.dataset.idx);
            var coord = evt.target.dataset.coord;
            if (!regions[idx] || !coord) return;
            var updated = Object.assign({}, regions[idx]);
            updated[coord] = Number(evt.target.value) || 0;
            regions[idx] = clampRegion(updated);
            selectedIdx = idx;
            drawOverlay();
            renderPreviewFrame();
        });
        regionsList.addEventListener("click", function (evt) {
            var del = evt.target.closest("[data-del-region]");
            if (del) {
                var idx = Number(del.dataset.delRegion);
                regions.splice(idx, 1);
                if (selectedIdx >= regions.length) selectedIdx = regions.length - 1;
                refreshAllVisuals();
            }
        });
    }

    document.querySelectorAll("[data-preset]").forEach(function (btn) {
        btn.addEventListener("click", function () {
            if (!hasVideoLoaded()) {
                setFeedback("Load a video first to place a watermark box.", true);
                return;
            }
            setFeedback("");
            var vw = video.videoWidth;
            var vh = video.videoHeight;
            var bw = Math.max(40, Math.round(vw * 0.22));
            var bh = Math.max(24, Math.round(vh * 0.11));
            var pad = Math.max(8, Math.round(Math.min(vw, vh) * 0.03));
            var preset = btn.dataset.preset;
            var box = { x: pad, y: pad, width: bw, height: bh };
            if (preset === "top_right") box = { x: vw - bw - pad, y: pad, width: bw, height: bh };
            else if (preset === "bottom_left") box = { x: pad, y: vh - bh - pad, width: bw, height: bh };
            else if (preset === "bottom_right") box = { x: vw - bw - pad, y: vh - bh - pad, width: bw, height: bh };
            else if (preset === "center") box = { x: Math.round((vw - bw) / 2), y: Math.round((vh - bh) / 2), width: bw, height: bh };
            regions.push(clampRegion(box));
            selectedIdx = regions.length - 1;
            refreshAllVisuals();
        });
    });

    if (clearRegionsBtn) {
        clearRegionsBtn.addEventListener("click", function () {
            regions = [];
            selectedIdx = -1;
            refreshAllVisuals();
        });
    }

    /* ---------- Video Loading & Transport ---------- */
    function loadVideoSrc(srcUrl, displayName, opts) {
        opts = opts || {};
        setFeedback("");
        hideProgress();
        if (resultPanel) resultPanel.style.display = "none";
        if (localObjectUrl && localObjectUrl !== srcUrl) {
            URL.revokeObjectURL(localObjectUrl);
            localObjectUrl = "";
        }
        if (opts.objectUrl) localObjectUrl = opts.objectUrl;
        localFileObj = opts.fileObj || null;
        sourceSavedName = opts.savedName || "";
        sourceDisplayName = displayName || "video.mp4";
        video.src = srcUrl;
        video.load();
    }

    video.addEventListener("loadedmetadata", function () {
        if (placeholder) placeholder.style.display = "none";
        if (playPauseBtn) playPauseBtn.disabled = false;
        if (seekSlider) {
            seekSlider.disabled = false;
            seekSlider.max = String(video.duration || 1);
            seekSlider.value = "0";
        }
        if (resolutionLabel) {
            resolutionLabel.textContent = video.videoWidth + " × " + video.videoHeight + " px";
        }
        if (timeDisplay) timeDisplay.textContent = "00:00 / " + fmtTime(video.duration);
        syncOverlaySize();
        // Auto-place a helpful initial box only if empty? Keep user in control, or clamp existing
        regions = regions.map(clampRegion);
        refreshAllVisuals();
    });

    video.addEventListener("loadeddata", function () {
        renderPreviewFrame();
    });

    video.addEventListener("seeked", function () {
        renderPreviewFrame();
    });

    video.addEventListener("timeupdate", function () {
        if (seekSlider && !video.seeking) seekSlider.value = String(video.currentTime || 0);
        if (timeDisplay) timeDisplay.textContent = fmtTime(video.currentTime) + " / " + fmtTime(video.duration);
    });

    video.addEventListener("play", function () {
        if (playPauseBtn) playPauseBtn.textContent = "Pause";
        if (!rafPreviewId) rafPreviewId = requestAnimationFrame(previewLoop);
    });

    video.addEventListener("pause", function () {
        if (playPauseBtn) playPauseBtn.textContent = "Play";
        if (rafPreviewId) {
            cancelAnimationFrame(rafPreviewId);
            rafPreviewId = 0;
        }
        renderPreviewFrame();
    });

    if (playPauseBtn) {
        playPauseBtn.addEventListener("click", function () {
            if (!hasVideoLoaded()) return;
            if (video.paused) video.play().catch(function () {});
            else video.pause();
        });
    }

    if (seekSlider) {
        seekSlider.addEventListener("input", function () {
            if (!hasVideoLoaded()) return;
            video.currentTime = Number(this.value) || 0;
        });
    }

    if (livePreviewToggle) livePreviewToggle.addEventListener("change", renderPreviewFrame);
    if (modeSelect) modeSelect.addEventListener("change", renderPreviewFrame);
    if (strengthRange) {
        strengthRange.addEventListener("input", function () {
            if (strengthVal) strengthVal.textContent = this.value;
            renderPreviewFrame();
        });
    }

    if (dropzone && fileInput) {
        dropzone.addEventListener("click", function () { fileInput.click(); });
        dropzone.addEventListener("keydown", function (e) {
            if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fileInput.click(); }
        });
        dropzone.addEventListener("dragover", function (e) {
            e.preventDefault();
            dropzone.classList.add("is-dragover");
        });
        dropzone.addEventListener("dragleave", function () {
            dropzone.classList.remove("is-dragover");
        });
        dropzone.addEventListener("drop", function (e) {
            e.preventDefault();
            dropzone.classList.remove("is-dragover");
            var f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
            if (f) {
                var url = URL.createObjectURL(f);
                if (savedSelect) savedSelect.value = "";
                loadVideoSrc(url, f.name, { objectUrl: url, fileObj: f });
            }
        });
        fileInput.addEventListener("change", function () {
            var f = this.files && this.files[0];
            if (f) {
                var url = URL.createObjectURL(f);
                if (savedSelect) savedSelect.value = "";
                loadVideoSrc(url, f.name, { objectUrl: url, fileObj: f });
            }
        });
    }

    if (savedSelect) {
        savedSelect.addEventListener("change", function () {
            var name = this.value;
            if (!name) return;
            loadVideoSrc("/download_file/" + encodeURIComponent(name) + "?inline=1", name, { savedName: name });
        });
    }

    if (loadDemoBtn) {
        loadDemoBtn.addEventListener("click", function () {
            if (savedSelect) savedSelect.value = "";
            loadVideoSrc("/static/video/infojoy-intro.mp4", "infojoy-intro.mp4", {});
        });
    }

    /* ---------- Browser Studio Export Engine ---------- */
    function pickSupportedMime() {
        var candidates = [
            "video/mp4;codecs=avc1.42E01E,mp4a.40.2",
            "video/mp4",
            "video/webm;codecs=vp9,opus",
            "video/webm;codecs=vp8,opus",
            "video/webm"
        ];
        if (typeof MediaRecorder === "undefined") return "";
        for (var i = 0; i < candidates.length; i++) {
            if (MediaRecorder.isTypeSupported(candidates[i])) return candidates[i];
        }
        return "";
    }

    async function runBrowserExport() {
        if (typeof MediaRecorder === "undefined" || !HTMLCanvasElement.prototype.captureStream) {
            throw new Error("This browser does not support in-browser video recording export. Try Chrome or Edge.");
        }
        var mime = pickSupportedMime();
        var vw = video.videoWidth;
        var vh = video.videoHeight;
        var duration = video.duration || 0;
        var mode = modeSelect ? modeSelect.value : "delogo";
        var strength = strengthRange ? Number(strengthRange.value) : 6;

        var exportCanvas = document.createElement("canvas");
        exportCanvas.width = vw;
        exportCanvas.height = vh;
        var eCtx = exportCanvas.getContext("2d", { willReadFrequently: true });

        var canvasStream = exportCanvas.captureStream(30);
        // Preserve audio cleanly without blasting speakers during export
        var prevMuted = video.muted;
        try {
            var AudioCtx = window.AudioContext || window.webkitAudioContext;
            if (AudioCtx) {
                if (!video._ijAudioCtx) {
                    var ac = new AudioCtx();
                    var srcNode = ac.createMediaElementSource(video);
                    var destNode = ac.createMediaStreamDestination();
                    srcNode.connect(destNode);
                    video._ijAudioCtx = ac;
                    video._ijAudioDest = destNode;
                }
                if (video._ijAudioCtx.state === "suspended") {
                    await video._ijAudioCtx.resume();
                }
                video.muted = false;
                video._ijAudioDest.stream.getAudioTracks().forEach(function (track) {
                    canvasStream.addTrack(track);
                });
            } else {
                var vStream = video.captureStream ? video.captureStream() : (video.mozCaptureStream ? video.mozCaptureStream() : null);
                if (vStream) {
                    vStream.getAudioTracks().forEach(function (track) {
                        canvasStream.addTrack(track);
                    });
                }
                video.muted = true;
            }
        } catch (e) {
            video.muted = true;
        }

        var chunks = [];
        var recOpts = mime ? { mimeType: mime, videoBitsPerSecond: 5000000 } : { videoBitsPerSecond: 5000000 };
        var recorder = new MediaRecorder(canvasStream, recOpts);
        recorder.ondataavailable = function (ev) {
            if (ev.data && ev.data.size > 0) chunks.push(ev.data);
        };

        var aborted = false;
        exportAbort = function () {
            aborted = true;
            try { video.pause(); } catch (e) {}
            try { if (recorder.state !== "inactive") recorder.stop(); } catch (e) {}
        };

        var donePromise = new Promise(function (resolve, reject) {
            recorder.onstop = function () {
                if (aborted) {
                    reject(new Error("Watermark export cancelled."));
                    return;
                }
                var outMime = mime && mime.indexOf("mp4") !== -1 ? "video/mp4" : "video/webm";
                var ext = outMime === "video/mp4" ? ".mp4" : ".webm";
                var blob = new Blob(chunks, { type: outMime });
                resolve({ blob: blob, ext: ext });
            };
            recorder.onerror = function (ev) {
                reject(new Error((ev && ev.error && ev.error.message) || "Recording failed."));
            };
        });

        video.pause();
        video.currentTime = 0;
        await new Promise(function (res) {
            var onSeeked = function () { video.removeEventListener("seeked", onSeeked); res(); };
            video.addEventListener("seeked", onSeeked);
        });

        recorder.start(250);
        setProgress(2, "Processing frames...");

        function drawExportFrame() {
            eCtx.drawImage(video, 0, 0, vw, vh);
            applyWatermarkRemovalToCanvas(eCtx, vw, vh, regions, mode, strength);
            if (duration > 0) {
                var pct = Math.min(99, (video.currentTime / duration) * 100);
                setProgress(pct, "Cleaning frame at " + fmtTime(video.currentTime) + " / " + fmtTime(duration));
            }
        }

        await video.play();

        await new Promise(function (resolve) {
            function step() {
                if (aborted || video.ended || video.paused) {
                    drawExportFrame();
                    resolve();
                    return;
                }
                drawExportFrame();
                requestAnimationFrame(step);
            }
            requestAnimationFrame(step);
        });

        video.muted = prevMuted;
        if (!aborted && recorder.state !== "inactive") {
            recorder.stop();
        }

        var result = await donePromise;
        setProgress(100, "Completed!");

        if (resultObjectUrl) URL.revokeObjectURL(resultObjectUrl);
        resultObjectUrl = URL.createObjectURL(result.blob);
        var base = sourceDisplayName.replace(/\.[^.]+$/, "") || "video";
        var outName = base + "_clean" + result.ext;

        if (resultPanel) resultPanel.style.display = "grid";
        if (resultVideo) resultVideo.src = resultObjectUrl;
        if (downloadOutputBtn) {
            downloadOutputBtn.href = resultObjectUrl;
            downloadOutputBtn.setAttribute("download", outName);
        }
        setFeedback("Watermark removed cleanly! Preview below or click Download Cleaned Video.", false);
    }

    /* ---------- Server FFmpeg Engine ---------- */
    async function runServerProcess() {
        setProgress(5, "Uploading / submitting to isolated workspace...");
        var resp;
        if (localFileObj) {
            var fd = new FormData();
            fd.append("authorized", "true");
            fd.append("mode", modeSelect ? modeSelect.value : "delogo");
            fd.append("strength", strengthRange ? strengthRange.value : "6");
            fd.append("regions", JSON.stringify(regions));
            fd.append("video", localFileObj);
            resp = await fetch("/api/watermark/process", {
                method: "POST",
                headers: clientHeaders(),
                body: fd
            });
        } else if (sourceSavedName) {
            resp = await fetch("/api/watermark/process", {
                method: "POST",
                headers: clientHeaders({ "Content-Type": "application/json" }),
                body: JSON.stringify({
                    authorized: true,
                    source_filename: sourceSavedName,
                    mode: modeSelect ? modeSelect.value : "delogo",
                    strength: Number(strengthRange ? strengthRange.value : 6),
                    regions: regions
                })
            });
        } else {
            throw new Error("Server FFmpeg engine requires a local file upload or one of your downloaded videos.");
        }

        var data = await resp.json().catch(function () { return {}; });
        if (!resp.ok || !data.success) {
            if (data && data.use_browser_studio) {
                throw new Error(data.error + " Switch Processing Engine to 'Browser Studio Engine'.");
            }
            throw new Error(data.error || "Server processing failed.");
        }

        activeServerJobId = data.job_id;
        pollServerJob(activeServerJobId);
    }

    async function pollServerJob(jobId) {
        clearTimeout(pollTimer);
        if (!jobId) return;
        try {
            var resp = await fetch("/api/watermark/status?job_id=" + encodeURIComponent(jobId), {
                cache: "no-store",
                headers: clientHeaders()
            });
            var data = await resp.json().catch(function () { return {}; });
            if (!resp.ok || !data.success) throw new Error(data.error || "Status failed.");
            var job = data.job;
            setProgress(job.percentage || 0, job.message || job.status);
            renderServerJobs();

            if (job.running) {
                pollTimer = setTimeout(function () { pollServerJob(jobId); }, 900);
                return;
            }
            activeServerJobId = "";
            setBusy(false);
            if (job.completed) {
                var dlUrl = "/api/watermark/download/" + encodeURIComponent(job.job_id);
                if (resultPanel) resultPanel.style.display = "grid";
                if (resultVideo) resultVideo.src = dlUrl + "?inline=1";
                if (downloadOutputBtn) {
                    downloadOutputBtn.href = dlUrl;
                    downloadOutputBtn.setAttribute("download", job.output_filename || "cleaned.mp4");
                }
                setFeedback("Server FFmpeg watermark removal completed!", false);
            } else {
                setFeedback(job.error || job.message || "Job did not complete.", true);
            }
        } catch (err) {
            activeServerJobId = "";
            setBusy(false);
            setFeedback(err.message || "Status polling failed.", true);
        }
    }

    async function renderServerJobs() {
        if (!jobsListEl) return;
        try {
            var resp = await fetch("/api/watermark/jobs", { cache: "no-store", headers: clientHeaders() });
            var data = await resp.json().catch(function () { return {}; });
            if (!resp.ok || !data.success) return;
            var jobs = data.jobs || [];
            if (!jobs.length) {
                jobsListEl.innerHTML = '<p style="font-size:13px; color:var(--text-muted);">No server watermark jobs in this ID yet.</p>';
                return;
            }
            jobsListEl.innerHTML = jobs.map(function (j) {
                return '<div class="wm-job-item">' +
                    '<div><strong style="font-size:14px; display:block;">' + escapeHtml(j.source_name) + '</strong>' +
                    '<span style="font-size:12px; color:var(--text-secondary);">' + escapeHtml(j.status) + " · " +
                    escapeHtml(j.mode) + " · " + Math.round(j.percentage || 0) + "%</span></div>" +
                    '<div style="display:flex; gap:8px;">' +
                    (j.completed && j.file_available ? '<a class="primary-button" style="min-height:34px; padding:6px 12px; font-size:12px;" href="/api/watermark/download/' + encodeURIComponent(j.job_id) + '">Download</a>' : "") +
                    '<button type="button" class="secondary-button" style="min-height:34px; padding:6px 10px; font-size:12px;" data-wm-del="' + escapeHtml(j.job_id) + '">Delete</button>' +
                    "</div></div>";
            }).join("");
        } catch (e) {}
    }

    if (jobsListEl) {
        jobsListEl.addEventListener("click", async function (evt) {
            var del = evt.target.closest("[data-wm-del]");
            if (!del) return;
            var jid = del.dataset.wmDel;
            await fetch("/api/watermark/delete", {
                method: "POST",
                headers: clientHeaders({ "Content-Type": "application/json" }),
                body: JSON.stringify({ job_id: jid })
            });
            renderServerJobs();
        });
    }
    if (refreshJobsBtn) refreshJobsBtn.addEventListener("click", renderServerJobs);

    function setBusy(busy) {
        if (processBtn) processBtn.disabled = busy;
        if (cancelBtn) cancelBtn.style.display = busy ? "inline-flex" : "none";
    }

    if (processBtn) {
        processBtn.addEventListener("click", async function () {
            setFeedback("");
            if (!hasVideoLoaded()) {
                setFeedback("Please load or select a video first.", true);
                return;
            }
            if (!regions.length) {
                setFeedback("Draw or add at least one watermark bounding box on the video.", true);
                return;
            }
            if (!authCheckbox || !authCheckbox.checked) {
                setFeedback("Please confirm you own or have permission to edit this video.", true);
                return;
            }
            setBusy(true);
            try {
                var eng = engineSelect ? engineSelect.value : "browser";
                if (eng === "server") {
                    await runServerProcess();
                } else {
                    await runBrowserExport();
                    setBusy(false);
                }
            } catch (err) {
                setBusy(false);
                setProgress(0, "Stopped");
                setFeedback(err && err.message ? err.message : "Processing failed.", true);
            }
        });
    }

    if (cancelBtn) {
        cancelBtn.addEventListener("click", async function () {
            if (exportAbort) {
                exportAbort();
                exportAbort = null;
            }
            if (activeServerJobId) {
                await fetch("/api/watermark/cancel", {
                    method: "POST",
                    headers: clientHeaders({ "Content-Type": "application/json" }),
                    body: JSON.stringify({ job_id: activeServerJobId })
                });
                activeServerJobId = "";
            }
            setBusy(false);
        });
    }

    window.addEventListener("resize", syncOverlaySize);
    window.addEventListener("infojoy:session-rotated", function () {
        if (savedSelect) {
            savedSelect.innerHTML = '<option value="">-- Or select from your saved downloads (0) --</option>';
        }
        renderServerJobs();
    });

    if (boot.preselectFile) {
        loadVideoSrc("/download_file/" + encodeURIComponent(boot.preselectFile) + "?inline=1", boot.preselectFile, { savedName: boot.preselectFile });
    }
    syncOverlaySize();
    renderServerJobs();
})();
