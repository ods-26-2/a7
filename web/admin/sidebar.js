/**
 * Componente compartilhado da barra lateral administrativa (Lexie).
 * Usado por /admin/gestor e /admin/metricas.
 */
(() => {
  const NAV_ITEMS = [
    { id: "gestor", href: "/admin/gestor", icon: "◫", label: "Gestão", paths: ["/admin/gestor"] },
    { id: "metricas", href: "/admin/metricas", icon: "⌂", label: "Métricas", paths: ["/admin/metricas"] },
  ];

  function renderSidebar(container) {
    const activeAttr = (container.dataset.active || "").toLowerCase();
    const currentPath = window.location.pathname.replace(/\/+$/, "") || "/";

    const linksHtml = NAV_ITEMS.map((item) => {
      const isActive = activeAttr
        ? activeAttr === item.id
        : item.paths.includes(currentPath);
      return `<a class="nav-item${isActive ? " active" : ""}" href="${item.href}"><span>${item.icon}</span> ${item.label}</a>`;
    }).join("\n        ");

    container.classList.add("sidebar");
    container.innerHTML = `
      <div class="brand">
        <span class="brand-name">lexie</span>
        <span class="brand-wave"></span>
      </div>
      <nav aria-label="Navegação administrativa">
        ${linksHtml}
      </nav>
      <div class="sidebar-footer">
        <button type="button" class="logout-btn" id="admin-logout-btn">Sair</button>
      </div>
    `;

    const logoutBtn = container.querySelector("#admin-logout-btn");
    if (logoutBtn) {
      logoutBtn.addEventListener("click", async () => {
        await fetch("/api/admin/logout", { method: "POST" });
        window.location.href = "/admin";
      });
    }
  }

  function init() {
    document.querySelectorAll("aside[data-lexie-sidebar]").forEach(renderSidebar);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
