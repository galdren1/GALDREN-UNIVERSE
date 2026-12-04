(() => {
  let saved;
  try { saved = localStorage.getItem("galdren-theme"); } catch {}
  document.documentElement.dataset.theme = saved === "light" || saved === "dark" ? saved : "dark";
})();
