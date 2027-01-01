/* INFOJOY — Interactive 3D Cinema Engine
 * Provides:
 *   1. GPU-friendly 3D perspective starfield & volumetric cinema prism canvas
 *   2. Interactive 3D card tilt + cursor-tracking specular glare
 *   3. 3D Z-plane hero stage parallax
 *   4. Magnetic buttons + radial click ripple
 *   5. Drag-to-scroll momentum for horizontal carousels
 *   6. Respects prefers-reduced-motion & pauses when tab is hidden
 */
(function () {
    "use strict";

    const reducedMotion =
        typeof window.matchMedia === "function" &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    const isTouchPrimary =
        typeof window.matchMedia === "function" &&
        window.matchMedia("(hover: none) and (pointer: coarse)").matches;

    /* ============================================================
       1. 3D DEPTH CANVAS (STARFIELD + FLOATING CINEMA PRISMS)
       ============================================================ */
    function initCinema3DCanvas() {
        if (reducedMotion) return;
        if (document.getElementById("cinema3dCanvas")) return;

        const canvas = document.createElement("canvas");
        canvas.id = "cinema3dCanvas";
        canvas.setAttribute("aria-hidden", "true");
        document.body.prepend(canvas);

        const ctx = canvas.getContext("2d", { alpha: true });
        if (!ctx) return;

        let width = 0;
        let height = 0;
        let dpr = 1;
        let rafId = null;
        let targetCamX = 0;
        let targetCamY = 0;
        let camX = 0;
        let camY = 0;
        let scrollBoost = 0;
        let lastScrollY = window.scrollY || 0;

        const PARTICLE_COUNT = window.innerWidth < 768 ? 42 : 78;
        const DEPTH = 1000;
        const FOV = 460;
        const COLORS = [
            "67, 136, 255",  // Electric Blue (#4388FF)
            "139, 92, 246",  // Cinema Violet (#8B5CF6)
            "255, 255, 255", // Crisp Starlight
            "161, 169, 183", // Subtle Slate
        ];

        const particles = [];
        for (let i = 0; i < PARTICLE_COUNT; i++) {
            const colorIdx = i % 11 === 0 ? 2 : i % 3 === 0 ? 1 : i % 2 === 0 ? 0 : 3;
            particles.push({
                x: (Math.random() - 0.5) * 1800,
                y: (Math.random() - 0.5) * 1200,
                z: Math.random() * DEPTH + 60,
                r: Math.random() * 2.2 + 0.8,
                speed: Math.random() * 0.45 + 0.25,
                color: COLORS[colorIdx],
                twinkle: Math.random() * Math.PI * 2,
            });
        }

        // 3D rotating wireframe octahedron/prism in hero upper-right space
        const prismVertices = [
            [0, -1, 0],
            [1, 0, 0],
            [0, 0, 1],
            [-1, 0, 0],
            [0, 0, -1],
            [0, 1, 0],
        ];
        const prismEdges = [
            [0, 1], [0, 2], [0, 3], [0, 4],
            [5, 1], [5, 2], [5, 3], [5, 4],
            [1, 2], [2, 3], [3, 4], [4, 1],
        ];
        let angleY = 0;
        let angleX = 0.35;

        function resize() {
            dpr = Math.min(window.devicePixelRatio || 1, 2);
            width = window.innerWidth;
            height = window.innerHeight;
            canvas.width = Math.floor(width * dpr);
            canvas.height = Math.floor(height * dpr);
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        }

        resize();
        window.addEventListener("resize", resize, { passive: true });

        if (!isTouchPrimary) {
            window.addEventListener("pointermove", function (e) {
                targetCamX = (e.clientX / Math.max(1, width) - 0.5) * 90;
                targetCamY = (e.clientY / Math.max(1, height) - 0.5) * 60;
            }, { passive: true });
        }

        window.addEventListener("scroll", function () {
            const cur = window.scrollY || 0;
            scrollBoost = Math.min(8, Math.abs(cur - lastScrollY) * 0.22);
            lastScrollY = cur;
        }, { passive: true });

        function render() {
            if (document.hidden) {
                rafId = null;
                return;
            }

            ctx.clearRect(0, 0, width, height);

            camX += (targetCamX - camX) * 0.06;
            camY += (targetCamY - camY) * 0.06;
            scrollBoost *= 0.92;

            const cx = width * 0.5;
            const cy = height * 0.5;

            // Draw 3D starfield / bokeh particles
            for (let i = 0; i < particles.length; i++) {
                const p = particles[i];
                p.z -= p.speed + scrollBoost * 0.65;
                p.twinkle += 0.025;

                if (p.z <= 20) {
                    p.z = DEPTH;
                    p.x = (Math.random() - 0.5) * 1800;
                    p.y = (Math.random() - 0.5) * 1200;
                }

                const scale = FOV / p.z;
                const sx = (p.x - camX * 1.4) * scale + cx;
                const sy = (p.y - camY * 1.4) * scale + cy;

                if (sx < -40 || sx > width + 40 || sy < -40 || sy > height + 40) {
                    continue;
                }

                const depthAlpha = Math.max(0.05, Math.min(0.75, 1 - p.z / DEPTH));
                const pulse = 0.78 + Math.sin(p.twinkle) * 0.22;
                const alpha = depthAlpha * pulse;
                const radius = Math.max(0.6, p.r * scale);

                ctx.beginPath();
                ctx.arc(sx, sy, radius, 0, Math.PI * 2);
                ctx.fillStyle = "rgba(" + p.color + "," + alpha.toFixed(3) + ")";
                ctx.fill();

                if (radius > 1.7) {
                    ctx.beginPath();
                    ctx.arc(sx, sy, radius * 2.6, 0, Math.PI * 2);
                    ctx.fillStyle = "rgba(" + p.color + "," + (alpha * 0.14).toFixed(3) + ")";
                    ctx.fill();
                }
            }

            // Draw subtle 3D rotating wireframe prism in background
            angleY += 0.0045;
            angleX = 0.35 + camY * 0.0025;
            const cosY = Math.cos(angleY);
            const sinY = Math.sin(angleY);
            const cosX = Math.cos(angleX);
            const sinX = Math.sin(angleX);

            const prismScale = Math.min(width, height) * 0.14;
            const originX = width * 0.78 - camX * 0.45;
            const originY = height * 0.28 - camY * 0.45;

            const projected = prismVertices.map(function (v) {
                const x1 = v[0] * cosY - v[2] * sinY;
                const z1 = v[0] * sinY + v[2] * cosY;
                const y2 = v[1] * cosX - z1 * sinX;
                const z2 = v[1] * sinX + z1 * cosX;
                const persp = 420 / (420 + z2 * 140);
                return [
                    originX + x1 * prismScale * persp,
                    originY + y2 * prismScale * persp,
                ];
            });

            ctx.save();
            ctx.lineWidth = 1;
            ctx.strokeStyle = "rgba(0, 212, 255, 0.11)";
            ctx.beginPath();
            for (let e = 0; e < prismEdges.length; e++) {
                const a = projected[prismEdges[e][0]];
                const b = projected[prismEdges[e][1]];
                ctx.moveTo(a[0], a[1]);
                ctx.lineTo(b[0], b[1]);
            }
            ctx.stroke();
            ctx.restore();

            rafId = requestAnimationFrame(render);
        }

        document.addEventListener("visibilitychange", function () {
            if (!document.hidden && rafId === null) {
                rafId = requestAnimationFrame(render);
            }
        });

        rafId = requestAnimationFrame(render);
    }

    /* ============================================================
       2. INTERACTIVE 3D CARD TILT + SPECULAR SHEEN
       ============================================================ */
    const TILT_SELECTOR = [
        ".media-card",
        ".dl-stat-card",
        ".detail-card",
        ".quality-btn",
        ".hero-search-panel",
        ".job-card",
        ".feature-card",
    ].join(",");

    function bindTiltCard(el) {
        if (!el || el.dataset.tiltBound === "1") return;
        el.dataset.tiltBound = "1";
        el.classList.add("ij-3d-tilt");

        if (reducedMotion || isTouchPrimary) return;

        const maxTilt = el.classList.contains("hero-search-panel") ? 4 : 9;

        el.addEventListener("pointermove", function (e) {
            const rect = el.getBoundingClientRect();
            if (!rect.width || !rect.height) return;
            const px = (e.clientX - rect.left) / rect.width;
            const py = (e.clientY - rect.top) / rect.height;
            const rx = (0.5 - py) * maxTilt * 2;
            const ry = (px - 0.5) * maxTilt * 2;

            el.style.setProperty("--rx", rx.toFixed(2) + "deg");
            el.style.setProperty("--ry", ry.toFixed(2) + "deg");
            el.style.setProperty("--glare-x", (px * 100).toFixed(1) + "%");
            el.style.setProperty("--glare-y", (py * 100).toFixed(1) + "%");
            el.classList.add("is-tilting");
        });

        el.addEventListener("pointerleave", function () {
            el.classList.remove("is-tilting");
            el.style.setProperty("--rx", "0deg");
            el.style.setProperty("--ry", "0deg");
        });
    }

    function scanTiltCards(root) {
        const scope = root && root.querySelectorAll ? root : document;
        scope.querySelectorAll(TILT_SELECTOR).forEach(bindTiltCard);
    }

    /* ============================================================
       3. HERO 3D Z-PLANE PARALLAX
       ============================================================ */
    function initHero3DParallax() {
        if (reducedMotion || isTouchPrimary) return;
        const hero = document.querySelector(".cinema-hero");
        if (!hero) return;

        const slides = hero.querySelector(".hero-slides");
        const info = hero.querySelector(".hero-info");

        hero.addEventListener("pointermove", function (e) {
            const rect = hero.getBoundingClientRect();
            if (!rect.width || !rect.height) return;
            const dx = (e.clientX - rect.left) / rect.width - 0.5;
            const dy = (e.clientY - rect.top) / rect.height - 0.5;
            if (slides) {
                slides.style.transform =
                    "scale(1.04) translate3d(" + (-dx * 16).toFixed(1) + "px, " + (-dy * 12).toFixed(1) + "px, 0)";
            }
            if (info) {
                info.style.transform =
                    "translate3d(" + (dx * 8).toFixed(1) + "px, " + (dy * 6).toFixed(1) + "px, 18px)";
            }
        });

        hero.addEventListener("pointerleave", function () {
            if (slides) slides.style.transform = "";
            if (info) info.style.transform = "";
        });
    }

    /* ============================================================
       4. MAGNETIC BUTTONS & RADIAL CLICK RIPPLE
       ============================================================ */
    const BTN_SELECTOR = ".primary-button, .secondary-button, .dl-nav-btn, .select-btn, .card-action-btn";

    function bindInteractiveButton(btn) {
        if (!btn || btn.dataset.ijBtnBound === "1") return;
        btn.dataset.ijBtnBound = "1";
        btn.classList.add("ij-ripple-host");

        if (!reducedMotion && !isTouchPrimary) {
            btn.addEventListener("pointermove", function (e) {
                const rect = btn.getBoundingClientRect();
                if (!rect.width || !rect.height) return;
                const dx = ((e.clientX - rect.left) / rect.width - 0.5) * 6;
                const dy = ((e.clientY - rect.top) / rect.height - 0.5) * 5;
                btn.style.setProperty("--mag-x", dx.toFixed(1) + "px");
                btn.style.setProperty("--mag-y", dy.toFixed(1) + "px");
            });
            btn.addEventListener("pointerleave", function () {
                btn.style.setProperty("--mag-x", "0px");
                btn.style.setProperty("--mag-y", "0px");
            });
        }

        btn.addEventListener("pointerdown", function (e) {
            if (reducedMotion) return;
            const rect = btn.getBoundingClientRect();
            const ripple = document.createElement("span");
            ripple.className = "ij-ripple";
            const size = Math.max(rect.width, rect.height) * 1.4;
            ripple.style.width = ripple.style.height = size + "px";
            ripple.style.left = (e.clientX - rect.left - size / 2) + "px";
            ripple.style.top = (e.clientY - rect.top - size / 2) + "px";
            btn.appendChild(ripple);
            setTimeout(function () {
                ripple.remove();
            }, 600);
        });
    }

    function scanButtons(root) {
        const scope = root && root.querySelectorAll ? root : document;
        scope.querySelectorAll(BTN_SELECTOR).forEach(bindInteractiveButton);
    }

    /* ============================================================
       5. DRAG-TO-SCROLL CAROUSEL INTERACTION
       ============================================================ */
    function initCarouselDrag(root) {
        const scope = root && root.querySelectorAll ? root : document;
        scope.querySelectorAll(".carousel-track").forEach(function (track) {
            if (track.dataset.dragBound === "1") return;
            track.dataset.dragBound = "1";

            let isDown = false;
            let startX = 0;
            let scrollLeft = 0;
            let moved = false;

            track.addEventListener("pointerdown", function (e) {
                if (e.button !== 0 || e.target.closest("button, a, input")) return;
                isDown = true;
                moved = false;
                startX = e.pageX - track.offsetLeft;
                scrollLeft = track.scrollLeft;
                track.classList.add("is-dragging");
            });

            window.addEventListener("pointerup", function () {
                if (!isDown) return;
                isDown = false;
                track.classList.remove("is-dragging");
            });

            track.addEventListener("pointermove", function (e) {
                if (!isDown) return;
                const x = e.pageX - track.offsetLeft;
                const walk = (x - startX) * 1.35;
                if (Math.abs(walk) > 5) moved = true;
                if (moved) {
                    e.preventDefault();
                    track.scrollLeft = scrollLeft - walk;
                }
            });
        });
    }

    /* ============================================================
       6. INTERACTIVE HEADER SESSION ID PILL
       ============================================================ */
    function initSessionPillClick() {
        const pill = document.getElementById("headerSessionIdPill");
        if (!pill || pill.dataset.pillBound === "1") return;
        pill.dataset.pillBound = "1";
        pill.setAttribute("role", "button");
        pill.setAttribute("tabindex", "0");
        pill.style.cursor = "pointer";

        function activate() {
            const profileBtn = document.getElementById("openProfileBtn");
            if (profileBtn) {
                profileBtn.click();
                return;
            }
            const code = pill.querySelector("[data-session-short-id]");
            if (code && navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(code.textContent.trim()).then(function () {
                    if (window.InfojoyUI && typeof window.InfojoyUI.showToast === "function") {
                        window.InfojoyUI.showToast("Workspace ID copied");
                    }
                }).catch(function () {});
            }
        }

        pill.addEventListener("click", activate);
        pill.addEventListener("keydown", function (e) {
            if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                activate();
            }
        });
    }

    /* ============================================================
       6. 3D CINEMATIC INTRO SEQUENCE
       ============================================================ */
    function initCinematicIntro() {
        const intro = document.getElementById("cinemaIntro");
        if (!intro) return;

        function dismiss() {
            if (intro.classList.contains("is-leaving")) return;
            try { sessionStorage.setItem("infojoy_intro_seen", "1"); } catch (_) {}
            intro.classList.add("is-leaving");
            window.setTimeout(function () {
                if (intro.parentNode) intro.parentNode.removeChild(intro);
            }, 600);
        }

        try {
            if (reducedMotion || sessionStorage.getItem("infojoy_intro_seen") === "1") {
                if (intro.parentNode) intro.parentNode.removeChild(intro);
                return;
            }
        } catch (_) {}

        const skipBtn = document.getElementById("skipCinemaIntro");
        if (skipBtn) {
            skipBtn.addEventListener("click", dismiss);
        }
        document.addEventListener("keydown", function onKey(e) {
            if (e.key === "Escape") {
                document.removeEventListener("keydown", onKey);
                dismiss();
            }
        });
        window.setTimeout(dismiss, 2200);
    }

    /* ============================================================
       BOOT & MUTATION OBSERVER FOR DYNAMIC CARDS
       ============================================================ */
    function boot() {
        initCinematicIntro();
        initCinema3DCanvas();
        initHero3DParallax();
        scanTiltCards(document);
        scanButtons(document);
        initCarouselDrag(document);
        initSessionPillClick();

        if (typeof MutationObserver === "function") {
            const observer = new MutationObserver(function (mutations) {
                for (let i = 0; i < mutations.length; i++) {
                    const added = mutations[i].addedNodes;
                    for (let j = 0; j < added.length; j++) {
                        const node = added[j];
                        if (node.nodeType === 1) {
                            if (node.matches && node.matches(TILT_SELECTOR)) bindTiltCard(node);
                            if (node.matches && node.matches(BTN_SELECTOR)) bindInteractiveButton(node);
                            scanTiltCards(node);
                            scanButtons(node);
                        }
                    }
                }
            });
            observer.observe(document.body, { childList: true, subtree: true });
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", boot);
    } else {
        boot();
    }
})();
