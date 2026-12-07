document.querySelector('[data-ui-act="datadir"]').addEventListener("click", () => {
  window.location.assign("shiguang-data://choose");
});
document.querySelector('[data-ui-act="reconnect"]').addEventListener("click", event => {
  event.currentTarget.disabled = true;
  const message = document.createElement("div");
  message.className = "toast";
  message.setAttribute("role", "status");
  message.textContent = "正在重新连接…";
  document.getElementById("toasts").replaceChildren(message);
  window.location.assign("shiguang-retry://start");
});
