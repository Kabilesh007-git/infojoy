/* INFOJOY — Shared Auth, Watchlist, History, Profile, Trailer & Carousel Engine */
(function () {
    "use strict";

    const WATCHLIST_KEY = "infojoy_watchlist_v1";
    const HISTORY_KEY = "infojoy_history_v1";
    const PROFILE_KEY = "infojoy_profile_v1";

    let currentUser = null;
    let serverWatchlist = null;
    let serverHistory = null;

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
        const list = readJson(WATCHLIST_KEY, []);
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

        const list = readJson(WATCHLIST_KEY, []);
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
        writeJson(WATCHLIST_KEY, arr.slice(0, 60));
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
        const hist = readJson(HISTORY_KEY, []);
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
        const hist = readJson(HISTORY_KEY, []);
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
        writeJson(HISTORY_KEY, filtered.slice(0, 16));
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
            const localProf = readJson(PROFILE_KEY, { name: "Cinema Lover", quality: "auto" });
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
                writeJson(PROFILE_KEY, { name: display_name, quality: preferred_quality });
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
                writeJson(HISTORY_KEY, []);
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

    window.InfojoyCatalog = {
        getWatchlist,
        toggleWatchlist,
        recordHistory,
        getHistory,
        openTrailer,
        syncWatchlistUI,
        getCurrentUser: () => currentUser,
    };

    /* Hydrate session on load */
    apiJson("/api/auth/me").then((res) => {
        if (res.ok && res.data && res.data.authenticated && res.data.user) {
            currentUser = res.data.user;
            serverWatchlist = res.data.watchlist || [];
            serverHistory = res.data.history || [];
        }
        syncAuthUI();
    }).catch(() => syncAuthUI());
})();
