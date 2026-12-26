/* INFOJOY — Advanced HLS / DASH / HTML5 Video Player Controller */
(function () {
    "use strict";

    function fmtTime(sec) {
        sec = Math.max(0, Math.floor(Number(sec) || 0));
        const h = Math.floor(sec / 3600);
        const m = Math.floor((sec % 3600) / 60);
        const s = sec % 60;
        const pad = (n) => String(n).padStart(2, "0");
        return (h > 0 ? pad(h) + ":" : "") + pad(m) + ":" + pad(s);
    }

    function initPlayerModal() {
        const modal = document.getElementById("videoPlayerModal");
        const container = document.getElementById("ijPlayerRoot");
        const video = document.getElementById("ijVideo");
        const playBtn = document.getElementById("ijPlayBtn");
        const seekBar = document.getElementById("ijSeekBar");
        const timeLabel = document.getElementById("ijTimeLabel");
        const muteBtn = document.getElementById("ijMuteBtn");
        const volSlider = document.getElementById("ijVolSlider");
        const speedSelect = document.getElementById("ijSpeedSelect");
        const qualitySelect = document.getElementById("ijQualitySelect");
        const subtitleSelect = document.getElementById("ijSubtitleSelect");
        const audioSelect = document.getElementById("ijAudioSelect");
        const statusEl = document.getElementById("ijPlayerStatus");
        const pipBtn = document.getElementById("ijPipBtn");
        const fsBtn = document.getElementById("ijFsBtn");
        const closeBtn = document.getElementById("closePlayerModal");
        const titleEl = document.getElementById("playerModalTitle");

        if (!modal || !video) return;

        let hlsInstance = null;
        let dashInstance = null;
        let activeMeta = null;
        let lastSyncTime = 0;

        function setStatus(text, isError) {
            if (!statusEl) return;
            if (!text) {
                statusEl.setAttribute("hidden", "");
                statusEl.textContent = "";
                return;
            }
            statusEl.textContent = text;
            statusEl.style.color = isError ? "#FCA5A5" : "#00D4FF";
            statusEl.removeAttribute("hidden");
        }

        function cleanupEngines() {
            if (hlsInstance) {
                try { hlsInstance.destroy(); } catch (e) {}
                hlsInstance = null;
            }
            if (dashInstance) {
                try { dashInstance.reset(); } catch (e) {}
                dashInstance = null;
            }
            video.querySelectorAll("track").forEach((t) => t.remove());
            if (qualitySelect) { qualitySelect.innerHTML = ""; qualitySelect.hidden = true; }
            if (subtitleSelect) { subtitleSelect.innerHTML = ""; subtitleSelect.hidden = true; }
            if (audioSelect) { audioSelect.innerHTML = ""; audioSelect.hidden = true; }
            setStatus("", false);
        }

        function togglePlay() {
            if (video.paused) {
                video.play().catch((err) => setStatus(`Playback error: ${err.message || "Unable to play"}`, true));
            } else {
                video.pause();
            }
        }

        function updatePlayLabel() {
            if (playBtn) playBtn.textContent = video.paused ? "Play" : "Pause";
        }

        function populateNativeSubtitles(subtitles) {
            if (!subtitleSelect) return;
            subtitleSelect.innerHTML = "";
            if (!subtitles || !subtitles.length) {
                subtitleSelect.hidden = true;
                return;
            }
            const offOpt = document.createElement("option");
            offOpt.value = "-1";
            offOpt.textContent = "Subtitles: Off";
            subtitleSelect.appendChild(offOpt);

            subtitles.forEach((sub, idx) => {
                const track = document.createElement("track");
                track.kind = "subtitles";
                track.label = sub.label || `Track ${idx + 1}`;
                track.srclang = sub.lang || "en";
                track.src = sub.src;
                if (idx === 0) track.default = true;
                video.appendChild(track);

                const opt = document.createElement("option");
                opt.value = String(idx);
                opt.textContent = `CC: ${track.label}`;
                subtitleSelect.appendChild(opt);
            });
            subtitleSelect.value = "0";
            subtitleSelect.hidden = false;
            setTimeout(() => {
                for (let i = 0; i < video.textTracks.length; i++) {
                    video.textTracks[i].mode = i === 0 ? "showing" : "disabled";
                }
            }, 60);
        }

        function openPlayer(opts) {
            cleanupEngines();
            const src = opts && opts.src;
            const title = (opts && opts.title) || "INFOJOY Player";
            const qualities = (opts && opts.qualities) || [];
            const subtitles = (opts && opts.subtitles) || [];
            activeMeta = (opts && opts.meta) || null;
            if (titleEl) titleEl.textContent = title;
            if (!src) {
                setStatus("No authorized video source available.", true);
                modal.removeAttribute("hidden");
                return;
            }

            const lowerSrc = String(src).toLowerCase();
            const isHls = lowerSrc.includes(".m3u8");
            const isDash = lowerSrc.includes(".mpd");

            if (isHls && typeof window.Hls !== "undefined" && window.Hls.isSupported()) {
                setStatus("Loading adaptive HLS stream...", false);
                hlsInstance = new window.Hls({ enableWorker: true, lowLatencyMode: true });
                hlsInstance.loadSource(src);
                hlsInstance.attachMedia(video);

                hlsInstance.on(window.Hls.Events.MANIFEST_PARSED, (_ev, data) => {
                    setStatus("", false);
                    if (qualitySelect && data.levels && data.levels.length > 0) {
                        qualitySelect.innerHTML = `<option value="-1">Auto (ABR)</option>`;
                        data.levels.forEach((lvl, idx) => {
                            const label = lvl.height ? `${lvl.height}p` : `${Math.round((lvl.bitrate || 0) / 1000)} kbps`;
                            const opt = document.createElement("option");
                            opt.value = String(idx);
                            opt.textContent = label;
                            qualitySelect.appendChild(opt);
                        });
                        qualitySelect.hidden = false;
                    }
                    video.play().catch(() => {});
                });

                hlsInstance.on(window.Hls.Events.SUBTITLE_TRACKS_UPDATED, (_ev, data) => {
                    if (!subtitleSelect || !data.subtitleTracks || !data.subtitleTracks.length) return;
                    subtitleSelect.innerHTML = `<option value="-1">Subtitles: Off</option>`;
                    data.subtitleTracks.forEach((t, idx) => {
                        const opt = document.createElement("option");
                        opt.value = String(idx);
                        opt.textContent = `CC: ${t.name || t.lang || "Track " + (idx + 1)}`;
                        subtitleSelect.appendChild(opt);
                    });
                    subtitleSelect.hidden = false;
                });

                hlsInstance.on(window.Hls.Events.AUDIO_TRACKS_UPDATED, (_ev, data) => {
                    if (!audioSelect || !data.audioTracks || data.audioTracks.length <= 1) return;
                    audioSelect.innerHTML = "";
                    data.audioTracks.forEach((t, idx) => {
                        const opt = document.createElement("option");
                        opt.value = String(idx);
                        opt.textContent = `Audio: ${t.name || t.lang || "Track " + (idx + 1)}`;
                        audioSelect.appendChild(opt);
                    });
                    audioSelect.hidden = false;
                });

                hlsInstance.on(window.Hls.Events.ERROR, (_ev, data) => {
                    if (data && data.fatal) {
                        setStatus(`Stream error (${data.type || "network"}).`, true);
                    }
                });
            } else if (isDash && typeof window.dashjs !== "undefined") {
                setStatus("Loading adaptive DASH stream...", false);
                dashInstance = window.dashjs.MediaPlayer().create();
                dashInstance.initialize(video, src, true);
                dashInstance.on(window.dashjs.MediaPlayer.events.STREAM_INITIALIZED, () => {
                    setStatus("", false);
                    const list = dashInstance.getBitrateInfoListFor("video") || [];
                    if (qualitySelect && list.length > 0) {
                        qualitySelect.innerHTML = `<option value="-1">Auto (ABR)</option>`;
                        list.forEach((b, idx) => {
                            const opt = document.createElement("option");
                            opt.value = String(idx);
                            opt.textContent = b.height ? `${b.height}p` : `${Math.round((b.bitrate || 0) / 1000)} kbps`;
                            qualitySelect.appendChild(opt);
                        });
                        qualitySelect.hidden = false;
                    }
                });
                dashInstance.on(window.dashjs.MediaPlayer.events.ERROR, () => {
                    setStatus("DASH stream playback error.", true);
                });
            } else {
                if (qualitySelect && qualities.length) {
                    qualitySelect.innerHTML = "";
                    qualities.forEach((q) => {
                        const opt = document.createElement("option");
                        opt.value = q.url;
                        opt.textContent = q.label;
                        qualitySelect.appendChild(opt);
                    });
                    qualitySelect.hidden = false;
                }
                populateNativeSubtitles(subtitles);
                video.src = src;
                video.load();
                video.play().catch(() => {});
            }
            modal.removeAttribute("hidden");
        }

        function closePlayer() {
            video.pause();
            cleanupEngines();
            video.removeAttribute("src");
            video.load();
            modal.setAttribute("hidden", "");
        }

        if (playBtn) playBtn.addEventListener("click", togglePlay);
        video.addEventListener("click", togglePlay);
        video.addEventListener("play", updatePlayLabel);
        video.addEventListener("pause", updatePlayLabel);
        video.addEventListener("waiting", () => setStatus("Buffering...", false));
        video.addEventListener("playing", () => setStatus("", false));
        video.addEventListener("error", () => setStatus("Video failed to load or format unsupported.", true));

        video.addEventListener("timeupdate", () => {
            if (!video.duration) return;
            if (seekBar) seekBar.value = String((video.currentTime / video.duration) * 100);
            if (timeLabel) timeLabel.textContent = `${fmtTime(video.currentTime)} / ${fmtTime(video.duration)}`;
            const now = Date.now();
            if (activeMeta && window.InfojoyCatalog && now - lastSyncTime > 5000) {
                lastSyncTime = now;
                window.InfojoyCatalog.recordHistory(Object.assign({}, activeMeta, {
                    progress_sec: video.currentTime,
                    duration_sec: video.duration,
                }));
            }
        });

        if (seekBar) {
            seekBar.addEventListener("input", () => {
                if (!video.duration) return;
                video.currentTime = (Number(seekBar.value) / 100) * video.duration;
            });
        }

        if (muteBtn) {
            muteBtn.addEventListener("click", () => {
                video.muted = !video.muted;
                muteBtn.textContent = video.muted ? "Unmute" : "Mute";
            });
        }

        if (volSlider) {
            volSlider.addEventListener("input", () => {
                video.volume = Number(volSlider.value);
                video.muted = video.volume === 0;
                if (muteBtn) muteBtn.textContent = video.muted ? "Unmute" : "Mute";
            });
        }

        if (speedSelect) {
            speedSelect.addEventListener("change", () => {
                video.playbackRate = Number(speedSelect.value) || 1;
            });
        }

        if (qualitySelect) {
            qualitySelect.addEventListener("change", () => {
                const val = qualitySelect.value;
                if (hlsInstance) {
                    hlsInstance.currentLevel = Number(val);
                } else if (dashInstance) {
                    const idx = Number(val);
                    dashInstance.updateSettings({ streaming: { abr: { autoSwitchBitrate: { video: idx < 0 } } } });
                    if (idx >= 0) dashInstance.setQualityFor("video", idx);
                } else {
                    const t = video.currentTime;
                    const wasPlaying = !video.paused;
                    video.src = val;
                    video.currentTime = t;
                    if (wasPlaying) video.play().catch(() => {});
                }
            });
        }

        if (subtitleSelect) {
            subtitleSelect.addEventListener("change", () => {
                const idx = Number(subtitleSelect.value);
                if (hlsInstance) {
                    hlsInstance.subtitleTrack = idx;
                } else {
                    for (let i = 0; i < video.textTracks.length; i++) {
                        video.textTracks[i].mode = i === idx ? "showing" : "disabled";
                    }
                }
            });
        }

        if (audioSelect) {
            audioSelect.addEventListener("change", () => {
                if (hlsInstance) hlsInstance.audioTrack = Number(audioSelect.value);
            });
        }

        if (pipBtn) {
            if (!document.pictureInPictureEnabled) {
                pipBtn.hidden = true;
            } else {
                pipBtn.addEventListener("click", async () => {
                    try {
                        if (document.pictureInPictureElement) await document.exitPictureInPicture();
                        else await video.requestPictureInPicture();
                    } catch (e) {}
                });
            }
        }

        if (fsBtn && container) {
            fsBtn.addEventListener("click", async () => {
                try {
                    if (document.fullscreenElement) await document.exitFullscreen();
                    else await container.requestFullscreen();
                } catch (e) {}
            });
        }

        if (closeBtn) closeBtn.addEventListener("click", closePlayer);
        modal.addEventListener("click", (e) => {
            if (e.target === modal) closePlayer();
        });

        document.addEventListener("keydown", (e) => {
            if (modal.hasAttribute("hidden")) return;
            if (e.key === "Escape") closePlayer();
            else if (e.key === " " || e.key.toLowerCase() === "k") { e.preventDefault(); togglePlay(); }
            else if (e.key.toLowerCase() === "f" && fsBtn) fsBtn.click();
            else if (e.key.toLowerCase() === "m" && muteBtn) muteBtn.click();
            else if (e.key === "ArrowRight") video.currentTime = Math.min(video.duration || 0, video.currentTime + 10);
            else if (e.key === "ArrowLeft") video.currentTime = Math.max(0, video.currentTime - 10);
        });

        window.InfojoyPlayer = { open: openPlayer, close: closePlayer };
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initPlayerModal);
    } else {
        initPlayerModal();
    }
})();
