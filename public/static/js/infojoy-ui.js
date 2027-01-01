/* INFOJOY — Shared Auth, Watchlist, History, Profile, Trailer & Carousel Engine */
(function () {
    "use strict";

    const WATCHLIST_KEY = "infojoy_watchlist_v1";
    const HISTORY_KEY = "infojoy_history_v1";
    const PROFILE_KEY = "infojoy_profile_v1";
    const LOCKED_UID_STORAGE = "infojoy_locked_uid";
    const LOCKED_SHORT_STORAGE = "infojoy_locked_short_uid";

    let currentUser = null;
    let serverWatchlist = null;
    let serverHistory = null;
    let clientId = "";
    let shortClientId = "";
    let hashedTag = "";

    try {
        clientId = sessionStorage.getItem(LOCKED_UID_STORAGE) || "";
        shortClientId = sessionStorage.getItem(LOCKED_SHORT_STORAGE) || "";
        hashedTag = sessionStorage.getItem("infojoy_hashed_tag") || "";
    } catch (e) {}

    function scopedKey(base) {
        return clientId ? `${base}_${clientId}` : base;
    }

    function setClientIdentity(uid, shortUid, hashTag) {
        if (!uid) return;
        clientId = String(uid);
        shortClientId = String(shortUid || uid.slice(0, 11).toUpperCase());
        if (hashTag) hashedTag = String(hashTag);
        try {
            sessionStorage.setItem(LOCKED_UID_STORAGE, clientId);
            sessionStorage.setItem(LOCKED_SHORT_STORAGE, shortClientId);
            if (hashedTag) sessionStorage.setItem("infojoy_hashed_tag", hashedTag);
        } catch (e) {}
        syncSessionIdUI();
    }

    function syncSessionIdUI() {
        document.querySelectorAll("[data-session-short-id]").forEach((el) => {
            el.textContent = shortClientId ? `ID: ${shortClientId}` : "ID: ...";
        });
        document.querySelectorAll("[data-session-full-id]").forEach((el) => {
            el.textContent = clientId || "Generating...";
        });
        document.querySelectorAll("[data-session-hashed-tag]").forEach((el) => {
            el.textContent = hashedTag || "u_...";
        });
    }

    function readJson(key, fallback) {
        try {
            const raw = localStorage.getItem(key);
            return raw ? JSON.parse(raw) : fallback;
        } catch (e) {
            return fallback;
        }
    }

    function writeJson(key, val) {
        try {
            localStorage.setItem(key, JSON.stringify(val));
        } catch (e) {}
    }

    function escapeHtml(str) {
        return String(str == null ? "" : str)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    /* CSRF: token is fetched (never embedded in cached HTML) and sent
       as X-CSRF-Token on every state-changing auth/user request. */
    let csrfToken = null;

    async function fetchCsrfToken() {
        const resp = await fetch("/api/csrf-token", { credentials: "same-origin" });
        const data = await resp.json().catch(() => ({}));
        csrfToken = data.csrf_token || null;
        return csrfToken;
    }

    async function apiJson(url, opts, _retried) {
        const options = Object.assign({}, opts || {});
        const method = String(options.method || "GET").toUpperCase();
        const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
        if (clientId) {
            headers["X-Infojoy-Client-Id"] = clientId;
        }
        if (method !== "GET" && method !== "HEAD") {
            if (!csrfToken) await fetchCsrfToken();
            if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
        }
        const resp = await fetch(url, Object.assign({}, options, {
            headers,
            credentials: "same-origin",
        }));
        const data = await resp.json().catch(() => ({}));
        if (data && data.csrf_token) csrfToken = data.csrf_token;
        if (data && data.user_id && url !== "/api/auth/me") {
            if (url === "/api/session/new" || url === "/api/auth/logout" || url === "/api/auth/login" || url === "/api/auth/register" || !clientId) {
                setClientIdentity(data.user_id, data.short_id, data.hashed_tag);
            } else if (data.hashed_tag && !hashedTag) {
                setClientIdentity(clientId, shortClientId, data.hashed_tag);
            }
        }
        if (resp.status === 403 && !_retried && method !== "GET" && method !== "HEAD") {
            csrfToken = null;
            await fetchCsrfToken();
            return apiJson(url, opts, true);
        }
        return { ok: resp.ok, status: resp.status, data };
    }

    /* ---------- Sticky Header Scroll State ---------- */
    const header = document.getElementById("siteHeader");
    if (header) {
        const onScroll = () => header.classList.toggle("is-scrolled", window.scrollY > 24);
        window.addEventListener("scroll", onScroll, { passive: true });
        onScroll();
    }

    /* ---------- Genres Dropdown ---------- */
    const genresBtn = document.getElementById("genresDropdownBtn");
    const genresMenu = document.getElementById("genresDropdownMenu");
    if (genresBtn && genresMenu) {
        genresBtn.addEventListener("click", function (e) {
            e.stopPropagation();
            const isHidden = genresMenu.hasAttribute("hidden");
            if (isHidden) {
                genresMenu.removeAttribute("hidden");
                genresBtn.setAttribute("aria-expanded", "true");
            } else {
                genresMenu.setAttribute("hidden", "");
                genresBtn.setAttribute("aria-expanded", "false");
            }
        });
        document.addEventListener("click", function (e) {
            if (!genresMenu.contains(e.target) && e.target !== genresBtn) {
                genresMenu.setAttribute("hidden", "");
                genresBtn.setAttribute("aria-expanded", "false");
            }
        });
    }

    /* ---------- Watchlist State (Server-Synced when Signed In) ---------- */
    function getWatchlist() {
        if (currentUser && Array.isArray(serverWatchlist)) return serverWatchlist;
        const list = readJson(scopedKey(WATCHLIST_KEY), []);
        return Array.isArray(list) ? list : [];
    }

    function isInWatchlist(id) {
        return getWatchlist().some((item) => item.id === id);
    }

    async function toggleWatchlist(item) {
        if (!item || !item.id) return false;
        if (currentUser) {
            const res = await apiJson("/api/user/watchlist", {
                method: "POST",
                body: JSON.stringify(item),
            });
            if (res.ok && res.data.success) {
                serverWatchlist = res.data.items || [];
                syncWatchlistUI();
                if (window.InfojoyUI) {
                    window.InfojoyUI.showToast(
                        res.data.saved ? `Added "${item.title}" to Watchlist` : `Removed "${item.title}" from Watchlist`
                    );
                }
                return res.data.saved;
            }
        }

        const list = readJson(scopedKey(WATCHLIST_KEY), []);
        const arr = Array.isArray(list) ? list : [];
        const idx = arr.findIndex((x) => x.id === item.id);
        let saved = false;
        if (idx >= 0) {
            arr.splice(idx, 1);
            saved = false;
            if (window.InfojoyUI) window.InfojoyUI.showToast(`Removed "${item.title}" from Watchlist`);
        } else {
            arr.unshift({
                id: item.id,
                title: item.title,
                poster: item.poster || "",
                year: item.year || "",
                rating: item.rating || "",
                media_type: item.media_type || "movie",
            });
            saved = true;
            if (window.InfojoyUI) window.InfojoyUI.showToast(`Added "${item.title}" to Watchlist`);
        }
        writeJson(scopedKey(WATCHLIST_KEY), arr.slice(0, 60));
        syncWatchlistUI();
        return saved;
    }

    function syncWatchlistUI() {
        const list = getWatchlist();
        const badge = document.getElementById("watchlistBadgeCount");
        if (badge) {
            badge.textContent = String(list.length);
            badge.setAttribute("data-count", String(list.length));
        }
        const syncSub = document.getElementById("watchlistSyncStatus");
        if (syncSub) {
            syncSub.textContent = currentUser ? `Synced to @${currentUser.username}` : "Saved on this device";
        }
        document.querySelectorAll("[data-watchlist-id]").forEach((btn) => {
            const id = btn.getAttribute("data-watchlist-id");
            const saved = isInWatchlist(id);
            btn.classList.toggle("is-saved", saved);
            btn.setAttribute("aria-pressed", saved ? "true" : "false");
            btn.title = saved ? "Remove from Watchlist" : "Add to Watchlist";
        });
        renderWatchlistDrawer();
    }

    function renderWatchlistDrawer() {
        const body = document.getElementById("watchlistDrawerBody");
        if (!body) return;
        const list = getWatchlist();
        if (!list.length) {
            body.innerHTML = `<div class="empty-state-box">
                <p style="color:var(--text-secondary); margin-bottom:12px;">Your watchlist is empty.</p>
                <a href="/discover" class="primary-button">Browse Titles</a>
            </div>`;
            return;
        }
        body.innerHTML = list.map((item) => `
            <div class="drawer-item">
                <img src="${escapeHtml(item.poster)}" alt="${escapeHtml(item.title)}" width="72" height="108" loading="lazy" decoding="async" referrerpolicy="no-referrer" onerror="this.style.visibility='hidden'">
                <div style="flex:1; min-width:0;">
                    <a href="/title/${encodeURIComponent(item.id)}" style="font-weight:600; font-size:14px; display:block; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${escapeHtml(item.title)}</a>
                    <span style="font-size:12px; color:var(--text-secondary);">${escapeHtml(item.year)} &bull; ${escapeHtml((item.media_type || "movie").toUpperCase())}</span>
                </div>
                <button type="button" class="icon-btn" data-remove-watchlist="${escapeHtml(item.id)}" aria-label="Remove">&times;</button>
            </div>
        `).join("");
        body.querySelectorAll("[data-remove-watchlist]").forEach((btn) => {
            btn.addEventListener("click", () => {
                const id = btn.getAttribute("data-remove-watchlist");
                const found = getWatchlist().find((x) => x.id === id);
                if (found) toggleWatchlist(found);
            });
        });
    }

    /* ---------- Viewing History / Continue Watching ---------- */
    function getHistory() {
        if (currentUser && Array.isArray(serverHistory)) return serverHistory;
        const hist = readJson(scopedKey(HISTORY_KEY), []);
        return Array.isArray(hist) ? hist : [];
    }

    async function recordHistory(item) {
        if (!item || !item.id) return;
        if (currentUser) {
            const res = await apiJson("/api/user/history", {
                method: "POST",
                body: JSON.stringify(item),
            });
            if (res.ok && res.data.success) {
                serverHistory = res.data.items || [];
                renderProfileHistory();
                return;
            }
        }
        const hist = readJson(scopedKey(HISTORY_KEY), []);
        const filtered = (Array.isArray(hist) ? hist : []).filter((x) => x.id !== item.id);
        filtered.unshift({
            id: item.id,
            title: item.title,
            poster: item.poster || "",
            year: item.year || "",
            rating: item.rating || "",
            media_type: item.media_type || "movie",
            progress_sec: item.progress_sec || 0,
            duration_sec: item.duration_sec || 0,
            viewed_at: Date.now(),
        });
        writeJson(scopedKey(HISTORY_KEY), filtered.slice(0, 16));
        renderProfileHistory();
    }

    function renderProfileHistory() {
        const container = document.getElementById("profileRecentList");
        if (!container) return;
        const hist = getHistory();
        if (!hist.length) {
            container.innerHTML = `<p style="font-size:12px; color:var(--text-muted);">No recently viewed titles yet.</p>`;
            return;
        }
        container.innerHTML = hist.slice(0, 6).map((item) => `
            <a href="/title/${encodeURIComponent(item.id)}" class="drawer-item" style="padding:8px;">
                <img src="${escapeHtml(item.poster)}" alt="" width="36" height="54" loading="lazy" decoding="async" referrerpolicy="no-referrer" style="width:36px; height:54px;">
                <div style="min-width:0;">
                    <strong style="font-size:13px; display:block; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${escapeHtml(item.title)}</strong>
                    <span style="font-size:11px; color:var(--text-secondary);">${escapeHtml(item.year)}</span>
                </div>
            </a>
        `).join("");
    }

    /* ---------- Drawers (Watchlist & Profile) ---------- */
    const backdrop = document.getElementById("drawerBackdrop");
    const watchlistDrawer = document.getElementById("watchlistDrawer");
    const profileDrawer = document.getElementById("profileDrawer");

    function closeDrawers() {
        if (backdrop) backdrop.setAttribute("hidden", "");
        if (watchlistDrawer) watchlistDrawer.setAttribute("hidden", "");
        if (profileDrawer) profileDrawer.setAttribute("hidden", "");
    }

    function openDrawer(drawer) {
        closeDrawers();
        if (!drawer) return;
        if (backdrop) backdrop.removeAttribute("hidden");
        drawer.removeAttribute("hidden");
    }

    const openWatchlistBtn = document.getElementById("openWatchlistBtn");
    const openProfileBtn = document.getElementById("openProfileBtn");
    if (openWatchlistBtn) openWatchlistBtn.addEventListener("click", () => openDrawer(watchlistDrawer));
    if (openProfileBtn) openProfileBtn.addEventListener("click", () => openDrawer(profileDrawer));
    document.querySelectorAll("[data-open-profile]").forEach((btn) =>
        btn.addEventListener("click", () => openDrawer(profileDrawer))
    );
    document.querySelectorAll("[data-open-watchlist]").forEach((btn) =>
        btn.addEventListener("click", () => openDrawer(watchlistDrawer))
    );
    if (backdrop) backdrop.addEventListener("click", closeDrawers);
    document.querySelectorAll("[data-close-drawer]").forEach((btn) => btn.addEventListener("click", closeDrawers));

    /* ---------- Auth & Profile Controls ---------- */
    const authSection = document.getElementById("authSection");
    const signedInBanner = document.getElementById("signedInBanner");
    const signedInUsername = document.getElementById("signedInUsername");
    const signedInEmail = document.getElementById("signedInEmail");
    const profileDrawerSub = document.getElementById("profileDrawerSub");
    const tabLoginBtn = document.getElementById("tabLoginBtn");
    const tabRegisterBtn = document.getElementById("tabRegisterBtn");
    const loginForm = document.getElementById("loginForm");
    const registerForm = document.getElementById("registerForm");
    const authFeedback = document.getElementById("authFeedback");
    const logoutBtn = document.getElementById("logoutBtn");
    const profileNameInput = document.getElementById("profileNameInput");
    const prefQualitySelect = document.getElementById("prefQualitySelect");
    const saveProfileBtn = document.getElementById("saveProfileBtn");
    const clearHistoryBtn = document.getElementById("clearHistoryBtn");

    function setAuthError(msg) {
        if (!authFeedback) return;
        if (msg) {
            authFeedback.textContent = msg;
            authFeedback.removeAttribute("hidden");
        } else {
            authFeedback.setAttribute("hidden", "");
        }
    }

    function syncAuthUI() {
        if (currentUser) {
            if (authSection) authSection.style.display = "none";
            if (signedInBanner) signedInBanner.style.display = "flex";
            if (signedInUsername) signedInUsername.textContent = `@${currentUser.username}`;
            if (signedInEmail) signedInEmail.textContent = currentUser.email || "";
            if (profileDrawerSub) profileDrawerSub.textContent = `Signed in as ${currentUser.display_name || currentUser.username}`;
            if (profileNameInput) profileNameInput.value = currentUser.display_name || currentUser.username;
            if (prefQualitySelect) prefQualitySelect.value = currentUser.preferred_quality || "auto";
        } else {
            if (authSection) authSection.style.display = "block";
            if (signedInBanner) signedInBanner.style.display = "none";
            if (profileDrawerSub) profileDrawerSub.textContent = "Sign in to sync across devices";
            const localProf = readJson(scopedKey(PROFILE_KEY), { name: "Cinema Lover", quality: "auto" });
            if (profileNameInput) profileNameInput.value = localProf.name || "Cinema Lover";
            if (prefQualitySelect) prefQualitySelect.value = localProf.quality || "auto";
        }
        syncWatchlistUI();
        renderProfileHistory();
        window.dispatchEvent(new CustomEvent("infojoy:auth-changed", { detail: { user: currentUser } }));
    }

    if (tabLoginBtn && tabRegisterBtn && loginForm && registerForm) {
        tabLoginBtn.addEventListener("click", () => {
            loginForm.style.display = "grid";
            registerForm.style.display = "none";
            tabLoginBtn.className = "primary-button";
            tabRegisterBtn.className = "secondary-button";
            setAuthError("");
        });
        tabRegisterBtn.addEventListener("click", () => {
            loginForm.style.display = "none";
            registerForm.style.display = "grid";
            tabLoginBtn.className = "secondary-button";
            tabRegisterBtn.className = "primary-button";
            setAuthError("");
        });
    }

    if (loginForm) {
        loginForm.addEventListener("submit", async (e) => {
            e.preventDefault();
            setAuthError("");
            const identifier = document.getElementById("loginIdentifier")?.value || "";
            const password = document.getElementById("loginPassword")?.value || "";
            const res = await apiJson("/api/auth/login", {
                method: "POST",
                body: JSON.stringify({ identifier, password }),
            });
            if (!res.ok || !res.data.success) {
                setAuthError(res.data.error || "Sign in failed.");
                return;
            }
            currentUser = res.data.user;
            serverWatchlist = res.data.watchlist || [];
            serverHistory = res.data.history || [];
            syncAuthUI();
            if (window.InfojoyUI) window.InfojoyUI.showToast(`Welcome back, ${currentUser.display_name}!`);
        });
    }

    if (registerForm) {
        registerForm.addEventListener("submit", async (e) => {
            e.preventDefault();
            setAuthError("");
            const username = document.getElementById("regUsername")?.value || "";
            const email = document.getElementById("regEmail")?.value || "";
            const password = document.getElementById("regPassword")?.value || "";
            const res = await apiJson("/api/auth/register", {
                method: "POST",
                body: JSON.stringify({ username, email, password }),
            });
            if (!res.ok || !res.data.success) {
                setAuthError(res.data.error || "Registration failed.");
                return;
            }
            currentUser = res.data.user;
            serverWatchlist = res.data.watchlist || [];
            serverHistory = res.data.history || [];
            syncAuthUI();
            if (window.InfojoyUI) window.InfojoyUI.showToast(`Account created for @${currentUser.username}`);
        });
    }

    if (logoutBtn) {
        logoutBtn.addEventListener("click", async () => {
            await apiJson("/api/auth/logout", { method: "POST" });
            currentUser = null;
            serverWatchlist = null;
            serverHistory = null;
            syncAuthUI();
            if (window.InfojoyUI) window.InfojoyUI.showToast("Signed out");
        });
    }

    if (saveProfileBtn) {
        saveProfileBtn.addEventListener("click", async () => {
            const display_name = (profileNameInput?.value || "Cinema Lover").trim();
            const preferred_quality = prefQualitySelect?.value || "auto";
            if (currentUser) {
                const res = await apiJson("/api/user/profile", {
                    method: "POST",
                    body: JSON.stringify({ display_name, preferred_quality }),
                });
                if (res.ok && res.data.user) {
                    currentUser = res.data.user;
                    syncAuthUI();
                }
            } else {
                writeJson(scopedKey(PROFILE_KEY), { name: display_name, quality: preferred_quality });
            }
            if (window.InfojoyUI) window.InfojoyUI.showToast("Profile preferences saved");
        });
    }

    if (clearHistoryBtn) {
        clearHistoryBtn.addEventListener("click", async () => {
            if (currentUser) {
                await apiJson("/api/user/history", { method: "DELETE" });
                serverHistory = [];
            } else {
                writeJson(scopedKey(HISTORY_KEY), []);
            }
            renderProfileHistory();
            if (window.InfojoyUI) window.InfojoyUI.showToast("Viewing history cleared");
        });
    }

    /* ---------- Trailer Modal ---------- */
    const trailerModal = document.getElementById("trailerModal");
    const trailerFrameWrap = document.getElementById("trailerFrameWrap");
    const trailerTitle = document.getElementById("trailerModalTitle");
    const closeTrailerBtn = document.getElementById("closeTrailerModal");

    function openTrailer(trailerId, title) {
        if (!trailerModal || !trailerFrameWrap || !trailerId) return;
        if (trailerTitle) trailerTitle.textContent = `${title || "Official"} — Trailer`;
        trailerFrameWrap.innerHTML = `<iframe src="https://www.youtube-nocookie.com/embed/${encodeURIComponent(trailerId)}?autoplay=1&rel=0" title="Trailer" allow="autoplay; encrypted-media; picture-in-picture" allowfullscreen></iframe>`;
        trailerModal.removeAttribute("hidden");
    }

    function closeTrailer() {
        if (!trailerModal || !trailerFrameWrap) return;
        trailerModal.setAttribute("hidden", "");
        trailerFrameWrap.innerHTML = "";
    }

    if (closeTrailerBtn) closeTrailerBtn.addEventListener("click", closeTrailer);
    if (trailerModal) {
        trailerModal.addEventListener("click", (e) => {
            if (e.target === trailerModal) closeTrailer();
        });
    }

    document.addEventListener("keydown", (e) => {
        if (e.key === "Escape") {
            closeDrawers();
            closeTrailer();
        }
    });

    /* ---------- Delegate Card Watchlist, Trailer & Carousel Buttons ---------- */
    document.addEventListener("click", (e) => {
        const wlBtn = e.target.closest("[data-watchlist-id]");
        if (wlBtn) {
            e.preventDefault();
            e.stopPropagation();
            toggleWatchlist({
                id: wlBtn.getAttribute("data-watchlist-id"),
                title: wlBtn.getAttribute("data-title"),
                poster: wlBtn.getAttribute("data-poster"),
                year: wlBtn.getAttribute("data-year"),
                rating: wlBtn.getAttribute("data-rating"),
                media_type: wlBtn.getAttribute("data-type") || "movie",
            });
            return;
        }

        const trBtn = e.target.closest("[data-trailer-id]");
        if (trBtn) {
            e.preventDefault();
            openTrailer(trBtn.getAttribute("data-trailer-id"), trBtn.getAttribute("data-title"));
            return;
        }

        const arrow = e.target.closest("[data-carousel-scroll]");
        if (arrow) {
            const targetId = arrow.getAttribute("data-carousel-target");
            const dir = Number(arrow.getAttribute("data-carousel-scroll")) || 1;
            const track = document.getElementById(targetId);
            if (track) {
                track.scrollBy({ left: dir * Math.max(360, track.clientWidth * 0.78), behavior: "smooth" });
            }
        }
    });

    async function rotateSessionId() {
        const res = await apiJson("/api/session/new", { method: "POST", body: "{}" });
        if (res.ok && res.data && res.data.user_id) {
            currentUser = null;
            serverWatchlist = null;
            serverHistory = null;
            setClientIdentity(res.data.user_id, res.data.short_id);
            syncAuthUI();
            if (window.InfojoyUI) window.InfojoyUI.showToast(`Switched to new isolated ID: ${res.data.short_id}`);
            window.dispatchEvent(new CustomEvent("infojoy:session-rotated", { detail: { user_id: res.data.user_id, short_id: res.data.short_id } }));
            return res.data;
        }
        return null;
    }

    const copySessionIdBtn = document.getElementById("copySessionIdBtn");
    const rotateSessionIdBtn = document.getElementById("rotateSessionIdBtn");
    if (copySessionIdBtn) {
        copySessionIdBtn.addEventListener("click", async () => {
            if (!clientId) return;
            try {
                await navigator.clipboard.writeText(clientId);
                if (window.InfojoyUI) window.InfojoyUI.showToast("Individual ID copied!");
            } catch (e) {}
        });
    }
    if (rotateSessionIdBtn) {
        rotateSessionIdBtn.addEventListener("click", async () => {
            await rotateSessionId();
        });
    }

    /* ============================================================
       SHARE POPUP, COPY LINK (WITH FALLBACK) & NATIVE SHARE
       ============================================================ */
    function showShareToast(msg) {
        if (window.InfojoyUI && typeof window.InfojoyUI.showToast === "function") {
            window.InfojoyUI.showToast(msg);
            return;
        }
        const toast = document.getElementById("infojoyShareToast");
        if (!toast) return;
        toast.textContent = msg;
        toast.classList.add("is-visible");
        clearTimeout(toast._hideTimer);
        toast._hideTimer = setTimeout(() => toast.classList.remove("is-visible"), 2600);
    }

    async function copyTextSafe(text) {
        if (!text) return false;
        if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
            try {
                await navigator.clipboard.writeText(text);
                return true;
            } catch (_) {}
        }
        try {
            const ta = document.createElement("textarea");
            ta.value = text;
            ta.setAttribute("readonly", "");
            ta.style.position = "fixed";
            ta.style.opacity = "0";
            document.body.appendChild(ta);
            ta.select();
            const ok = document.execCommand("copy");
            document.body.removeChild(ta);
            return !!ok;
        } catch (_) {
            return false;
        }
    }

    function openShareModal({ title, details, poster, url }) {
        const modal = document.getElementById("shareModal");
        if (!modal) return;
        const absUrl = url ? new URL(url, window.location.origin).href : window.location.href;
        const titleEl = document.getElementById("sharePreviewTitle");
        const detailsEl = document.getElementById("sharePreviewDetails");
        const posterEl = document.getElementById("sharePreviewPoster");
        const inputEl = document.getElementById("shareUrlInput");
        const openBtn = document.getElementById("shareModalOpenBtn");

        if (titleEl) titleEl.textContent = title || "INFOJOY";
        if (detailsEl) detailsEl.textContent = details || "Discover on INFOJOY — Infinity of Joy";
        if (posterEl && poster) posterEl.src = poster;
        if (inputEl) inputEl.value = absUrl;
        if (openBtn) openBtn.href = absUrl;

        modal.hidden = false;
        modal.dataset.shareTitle = title || "INFOJOY";
        modal.dataset.shareUrl = absUrl;
    }

    function closeShareModal() {
        const modal = document.getElementById("shareModal");
        if (modal) modal.hidden = true;
    }

    document.getElementById("closeShareModal")?.addEventListener("click", closeShareModal);
    document.getElementById("shareModal")?.addEventListener("click", (e) => {
        if (e.target && e.target.id === "shareModal") closeShareModal();
    });
    document.getElementById("shareModalCopyBtn")?.addEventListener("click", async () => {
        const inputEl = document.getElementById("shareUrlInput");
        const ok = await copyTextSafe(inputEl ? inputEl.value : window.location.href);
        showShareToast(ok ? "Link copied to clipboard." : "Could not copy link. Select and copy manually.");
    });
    document.getElementById("shareModalNativeBtn")?.addEventListener("click", async () => {
        const modal = document.getElementById("shareModal");
        const url = modal?.dataset.shareUrl || window.location.href;
        const title = modal?.dataset.shareTitle || "INFOJOY";
        if (navigator.share) {
            try {
                await navigator.share({ title, text: "Discover this movie on INFOJOY.", url });
                return;
            } catch (err) {
                if (err && err.name === "AbortError") return;
            }
        }
        const ok = await copyTextSafe(url);
        showShareToast(ok ? "Native share unavailable — link copied!" : "Copy the link above to share.");
    });

    document.addEventListener("click", async (e) => {
        const copyBtn = e.target.closest("[data-copy-link]");
        if (copyBtn) {
            e.preventDefault();
            e.stopPropagation();
            const rawUrl = copyBtn.getAttribute("data-copy-link") || window.location.href;
            const absUrl = new URL(rawUrl, window.location.origin).href;
            const ok = await copyTextSafe(absUrl);
            showShareToast(ok ? "Movie link copied!" : "Copy failed — use Share popup.");
            return;
        }
        const shareBtn = e.target.closest("[data-share-trigger]");
        if (shareBtn) {
            e.preventDefault();
            e.stopPropagation();
            const title = shareBtn.getAttribute("data-share-title") || "INFOJOY";
            const details = shareBtn.getAttribute("data-share-details") || "";
            const poster = shareBtn.getAttribute("data-share-poster") || "";
            const rawUrl = shareBtn.getAttribute("data-share-url") || window.location.href;
            const absUrl = new URL(rawUrl, window.location.origin).href;
            if (navigator.share && shareBtn.hasAttribute("data-native-first")) {
                try {
                    await navigator.share({ title, text: "Discover this movie on INFOJOY.", url: absUrl });
                    return;
                } catch (err) {
                    if (err && err.name === "AbortError") return;
                }
            }
            openShareModal({ title, details, poster, url: absUrl });
        }
    });

    window.InfojoyCatalog = {
        getWatchlist,
        toggleWatchlist,
        recordHistory,
        getHistory,
        openTrailer,
        openShareModal,
        copyTextSafe,
        syncWatchlistUI,
        getCurrentUser: () => currentUser,
        getClientId: () => clientId,
        getShortClientId: () => shortClientId,
        rotateSessionId,
    };

    syncSessionIdUI();

    /* Hydrate session & pinned random individual ID on load */
    apiJson("/api/auth/me").then((res) => {
        if (res.ok && res.data) {
            if (res.data.user_id) {
                setClientIdentity(res.data.user_id, res.data.short_id);
            }
            if (res.data.authenticated && res.data.user) {
                currentUser = res.data.user;
                serverWatchlist = res.data.watchlist || [];
                serverHistory = res.data.history || [];
            }
        }
        syncAuthUI();
    }).catch(() => syncAuthUI());
})();
