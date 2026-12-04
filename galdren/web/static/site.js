const themeKey = "galdren-theme";
function setTheme(theme, persist = false) {
  document.documentElement.dataset.theme = theme;
  const isDark = theme === "dark";
  document.querySelectorAll("[data-theme-toggle]").forEach((button) => {
    button.setAttribute("aria-pressed", String(isDark));
    button.setAttribute("aria-label", isDark ? "Включить светлую тему" : "Включить тёмную тему");
    const icon = button.querySelector("[data-theme-icon]");
    if (icon) icon.textContent = isDark ? "☀" : "☾";
  });
  const themeColor = document.querySelector("[data-theme-color]");
  if (themeColor) themeColor.setAttribute("content", isDark ? "#090f1a" : "#edf0f3");
  if (persist) {
    try {
      localStorage.setItem(themeKey, theme);
    } catch (_error) {
      // Theme still works for the current page when storage is unavailable.
    }
  }
}

setTheme(document.documentElement.dataset.theme || "dark");

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll("[data-theme-toggle]").forEach((button) => {
    button.addEventListener("click", () => {
      const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      setTheme(next, true);
    });
  });

  const toggle = document.querySelector("[data-menu-toggle]");
  const header = document.querySelector(".topbar");
  if (toggle && header) {
    header.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && header.classList.contains("menu-open")) {
        toggle.click();
        toggle.focus();
      }
    });
    toggle.addEventListener("click", () => {
      const open = header.classList.toggle("menu-open");
      toggle.setAttribute("aria-expanded", String(open));
    });
  }
  document.querySelectorAll("form[data-auto-submit] select").forEach((select) => {
    select.addEventListener("change", () => select.form?.requestSubmit());
  });
  document.querySelectorAll("form[data-confirm]").forEach((form) => {
    form.addEventListener("submit", (event) => {
      if (!window.confirm(form.dataset.confirm || "Продолжить?")) event.preventDefault();
    });
  });
});
