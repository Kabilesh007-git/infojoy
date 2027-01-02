/* Shared lightweight UI helpers for INFOJOY */
(function () {
    "use strict";

    const menuButton = document.getElementById("menuButton");
    const closeMenu = document.getElementById("closeMenu");
    const sideMenu = document.getElementById("sideMenu");
    const menuOverlay = document.getElementById("menuOverlay");

    function openMenu() {
        if (!sideMenu || !menuOverlay) return;
        sideMenu.classList.add("active");
        menuOverlay.classList.add("active");
        document.body.classList.add("menu-open");
        if (menuButton) menuButton.setAttribute("aria-expanded", "true");
    }

    function closeSideMenu() {
        if (!sideMenu || !menuOverlay) return;
        sideMenu.classList.remove("active");
        menuOverlay.classList.remove("active");
        document.body.classList.remove("menu-open");
        if (menuButton) menuButton.setAttribute("aria-expanded", "false");
    }

    if (menuButton) menuButton.addEventListener("click", openMenu);
    if (closeMenu) closeMenu.addEventListener("click", closeSideMenu);
    if (menuOverlay) menuOverlay.addEventListener("click", closeSideMenu);

    document.addEventListener("keydown", function (event) {
        if (event.key === "Escape") {
            closeSideMenu();
        }
    });

    document.querySelectorAll(".side-links a").forEach(function (link) {
        link.addEventListener("click", closeSideMenu);
    });

    const yearEl = document.getElementById("year");
    if (yearEl) {
        yearEl.textContent = String(new Date().getFullYear());
    }

    let toastTimer = null;
    function showToast(text) {
        const toast = document.getElementById("toast");
        if (!toast) return;
        toast.textContent = text;
        toast.classList.add("show");
        clearTimeout(toastTimer);
        toastTimer = setTimeout(function () {
            toast.classList.remove("show");
        }, 2600);
    }

    window.InfojoyUI = {
        showToast: showToast,
        closeSideMenu: closeSideMenu
    };

    /* Live system status monitor driven by actual /api/health endpoint */
    const statusBtn = document.getElementById("systemStatusBtn");
    const statusText = document.getElementById("systemStatusText");
    const statusPopover = document.getElementById("systemStatusPopover");
    const statusEnvLabel = document.getElementById("statusEnvLabel");
    const statusConnVal = document.getElementById("statusConnVal");
    const statusApiVal = document.getElementById("statusApiVal");
    const statusSearchVal = document.getElementById("statusSearchVal");
    const statusStorageVal = document.getElementById("statusStorageVal");
    const statusJobStoreVal = document.getElementById("statusJobStoreVal");
    const statusWarningNote = document.getElementById("statusWarningNote");
    const statusCheckedAt = document.getElementById("statusCheckedAt");
    const statusRefreshBtn = document.getElementById("statusRefreshBtn");

    let healthTimer = null;
    let healthFailures = 0;
    let lastHealthCheckAt = 0;
    let healthInFlight = false;

    function formatComponentState(state) {
        const s = String(state || "").toLowerCase();
        if (s === "online" || s === "ok") return { label: "Online", cls: "is-online" };
        if (s === "degraded") return { label: "Degraded", cls: "is-degraded" };
        if (s === "connecting") return { label: "Connecting", cls: "is-connecting" };
        return { label: "Unavailable", cls: "is-unavailable" };
    }

    function applyComponentValue(el, state, extra) {
        if (!el) return;
        const info = formatComponentState(state);
        el.textContent = extra ? info.label + " (" + extra + ")" : info.label;
        el.className = "status-val " + info.cls;
    }

    function setGlobalState(state, label) {
        if (!statusBtn || !statusText) return;
        statusBtn.className = "status-trigger state-" + state;
        statusText.textContent = label;
    }

    async function checkSystemHealth(force) {
        if (!statusBtn) return;
        if (healthInFlight) return;
        const nowMs = Date.now();
        if (!force && lastHealthCheckAt && (nowMs - lastHealthCheckAt) < 10000) {
            return;
        }
        clearTimeout(healthTimer);
        healthInFlight = true;

        if (typeof navigator !== "undefined" && navigator.onLine === false) {
            setGlobalState("unavailable", "Offline");
            applyComponentValue(statusConnVal, "unavailable");
            applyComponentValue(statusApiVal, "unavailable");
            applyComponentValue(statusSearchVal, "unavailable");
            applyComponentValue(statusStorageVal, "unavailable");
            applyComponentValue(statusJobStoreVal, "unavailable");
            if (statusEnvLabel) statusEnvLabel.textContent = "No network";
            if (statusCheckedAt) statusCheckedAt.textContent = "Browser offline";
            return;
        }

        const controller = typeof AbortController === "function" ? new AbortController() : null;
        const abortId = controller ? setTimeout(function () { controller.abort(); }, 6000) : null;

        try {
            const resp = await fetch("/api/health", {
                cache: "no-store",
                signal: controller ? controller.signal : undefined
            });
            if (!resp.ok) {
                throw new Error("HTTP " + resp.status);
            }
            const data = await resp.json();
            const overall = String(data.overall_status || (data.status === "ok" ? "online" : "unavailable")).toLowerCase();

            if (overall === "online") {
                setGlobalState("online", "Online");
            } else if (overall === "degraded") {
                setGlobalState("degraded", "Degraded");
            } else {
                setGlobalState("unavailable", "Service unavailable");
            }

            if (statusEnvLabel) {
                statusEnvLabel.textContent = data.environment === "vercel" ? "Cloud" : "Local";
            }

            const comps = data.components || {};
            applyComponentValue(statusConnVal, "online");
            applyComponentValue(statusApiVal, comps.api ? comps.api.status : "online");
            applyComponentValue(
                statusSearchVal,
                comps.search ? comps.search.status : "online",
                comps.search && typeof comps.search.cached_titles === "number" && comps.search.cached_titles > 0
                    ? comps.search.cached_titles + " cached"
                    : ""
            );
            applyComponentValue(
                statusStorageVal,
                comps.storage ? comps.storage.status : (data.storage && data.storage.ok ? "online" : "unavailable"),
                data.storage && data.storage.backend ? data.storage.backend : ""
            );
            applyComponentValue(
                statusJobStoreVal,
                comps.job_store ? comps.job_store.status : (data.job_store && data.job_store.ok ? "online" : "unavailable"),
                data.job_store && data.job_store.backend ? data.job_store.backend : ""
            );

            if (statusWarningNote) {
                const warnings = Array.isArray(data.warnings) ? data.warnings : [];
                if (warnings.length > 0) {
                    statusWarningNote.textContent = warnings[0];
                    statusWarningNote.hidden = false;
                } else {
                    statusWarningNote.textContent = "";
                    statusWarningNote.hidden = true;
                }
            }

            if (statusCheckedAt) {
                const now = new Date();
                statusCheckedAt.textContent = "Checked " + now.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
            }
            healthFailures = 0;
        } catch (err) {
            healthFailures += 1;
            setGlobalState("unavailable", "Service unavailable");
            applyComponentValue(statusConnVal, "unavailable");
            applyComponentValue(statusApiVal, "unavailable");
            applyComponentValue(statusSearchVal, "unavailable");
            applyComponentValue(statusStorageVal, "unavailable");
            applyComponentValue(statusJobStoreVal, "unavailable");
            if (statusEnvLabel) statusEnvLabel.textContent = "Unreachable";
            if (statusCheckedAt) statusCheckedAt.textContent = "Health check failed";
        } finally {
            healthInFlight = false;
            lastHealthCheckAt = Date.now();
            if (abortId) clearTimeout(abortId);
            const baseMs = document.hidden ? 60000 : 30000;
            const backoffMs = healthFailures > 0
                ? Math.min(240000, baseMs * Math.pow(2, Math.min(healthFailures - 1, 3)))
                : baseMs;
            healthTimer = setTimeout(function () { checkSystemHealth(true); }, backoffMs);
        }
    }

    if (statusBtn && statusPopover) {
        statusBtn.addEventListener("click", function (event) {
            event.stopPropagation();
            const isOpen = !statusPopover.hidden;
            statusPopover.hidden = isOpen;
            statusBtn.setAttribute("aria-expanded", String(!isOpen));
            if (!isOpen) checkSystemHealth(true);
        });

        document.addEventListener("click", function (event) {
            if (!statusPopover.hidden && !statusPopover.contains(event.target) && !statusBtn.contains(event.target)) {
                statusPopover.hidden = true;
                statusBtn.setAttribute("aria-expanded", "false");
            }
        });

        document.addEventListener("keydown", function (event) {
            if (event.key === "Escape" && !statusPopover.hidden) {
                statusPopover.hidden = true;
                statusBtn.setAttribute("aria-expanded", "false");
                statusBtn.focus();
            }
        });

        if (statusRefreshBtn) {
            statusRefreshBtn.addEventListener("click", function () {
                setGlobalState("connecting", "Connecting");
                checkSystemHealth(true);
            });
        }

        window.addEventListener("online", function () { checkSystemHealth(true); });
        window.addEventListener("offline", function () { checkSystemHealth(true); });
        document.addEventListener("visibilitychange", function () {
            if (!document.hidden && (Date.now() - lastHealthCheckAt) >= 15000) {
                checkSystemHealth(true);
            }
        });

        checkSystemHealth(true);
    }
})();

/* Hero screen: crossfade backdrops with a "now showing" caption. */
(function () {
    "use strict";
    var slides = Array.prototype.slice.call(
        document.querySelectorAll(".hero-backdrops img[data-hero-title]"));
    var titleEl = document.getElementById("heroNowTitle");
    var dotsEl = document.getElementById("heroDots");
    if (slides.length < 2 || !titleEl || !dotsEl) return;
    var reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    var current = 0, timer = null;
    var dots = slides.map(function (slide, i) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.setAttribute("aria-label", "Show " + slide.dataset.heroTitle);
        btn.setAttribute("aria-current", i === 0 ? "true" : "false");
        btn.innerHTML = "<i></i>";
        btn.addEventListener("click", function () { show(i); restart(); });
        dotsEl.appendChild(btn);
        return btn;
    });
    function show(i) {
        current = i;
        slides.forEach(function (slide, j) { slide.classList.toggle("active", j === i); });
        dots.forEach(function (dot, j) { dot.setAttribute("aria-current", j === i ? "true" : "false"); });
        titleEl.textContent = slides[i].dataset.heroTitle;
    }
    function restart() {
        clearInterval(timer);
        if (!reduced) timer = setInterval(function () { show((current + 1) % slides.length); }, 6000);
    }
    document.addEventListener("visibilitychange", function () {
        if (document.hidden) clearInterval(timer); else restart();
    });
    restart();
})();
