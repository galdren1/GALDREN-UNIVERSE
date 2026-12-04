document.addEventListener("DOMContentLoaded", () => {
  const root = document.querySelector("[data-chat]");
  if (!root) return;
  const list = root.querySelector("[data-messages]");
  const form = root.querySelector("[data-chat-form]");
  const status = root.querySelector("[data-chat-status]");
  const csrf = root.dataset.csrf;
  let latest = 0;
  list.querySelectorAll("[data-message-id]").forEach((item) => {
    latest = Math.max(latest, Number(item.dataset.messageId));
  });
  const append = (message) => {
    if (message.id) latest = Math.max(latest, Number(message.id));
    const item = document.createElement("article");
    item.className = `chat-message${Number(message.from_admin) ? " is-admin" : ""}`;
    const body = document.createElement("p");
    body.textContent = message.text || "";
    const time = document.createElement("time");
    time.textContent = message.created_at || "Сейчас";
    if (message.text) item.append(body);
    if (message.file_url) {
      const link = document.createElement("a");
      link.href = message.file_url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      const image = document.createElement("img");
      image.src = message.file_url;
      image.alt = "Изображение из переписки";
      image.loading = "lazy";
      link.append(image);
      item.append(link);
    }
    item.append(time);
    list.append(item);
    list.scrollTop = list.scrollHeight;
  };
  const poll = async () => {
    try {
      const separator = root.dataset.pollUrl.includes("?") ? "&" : "?";
      const response = await fetch(`${root.dataset.pollUrl}${separator}after=${latest}`, {credentials: "same-origin"});
      if (!response.ok) throw new Error("Не удалось обновить сообщения.");
      const payload = await response.json();
      if (payload.messages.length) {
        list.querySelector(".chat-empty")?.remove();
        payload.messages.forEach(append);
      }
      if (!latest && !payload.messages.length && !list.children.length) {
        list.innerHTML = "";
        const empty = document.createElement("p");
        empty.className = "chat-empty";
        empty.textContent = "Начните переписку сообщением ниже.";
        list.append(empty);
      }
      status.textContent = "";
    } catch (error) {
      status.textContent = "Связь временно недоступна. Попробуем ещё раз.";
    }
  };
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const field = form.elements.text;
    const value = field.value.trim();
    if (!value) return;
    const data = new FormData();
    data.set("text", value);
    data.set("user_id", root.dataset.userId);
    data.set("csrf_token", csrf);
    const file = form.elements.file?.files?.[0];
    if (file) data.set("file", file);
    try {
      const response = await fetch(root.dataset.sendUrl, {method: "POST", body: data, credentials: "same-origin", headers: {"X-CSRF-Token": csrf}});
      if (!response.ok) throw new Error("Не удалось отправить сообщение.");
      field.value = "";
      if (form.elements.file) form.elements.file.value = "";
      await poll();
    } catch (error) {
      status.textContent = "Не удалось отправить сообщение. Проверьте соединение и повторите.";
    }
  });
  poll();
  window.setInterval(poll, 5000);
});
