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
})();
