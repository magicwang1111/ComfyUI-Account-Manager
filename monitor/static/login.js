"use strict";
(() => {
  const form = document.getElementById("login-form");
  const error = document.getElementById("login-error");
  const submit = document.getElementById("login-submit");
  const password = document.getElementById("password");
  document.getElementById("password-toggle").addEventListener("click", event => {
    const show = password.type === "password";
    password.type = show ? "text" : "password";
    event.currentTarget.textContent = show ? "隐藏" : "显示";
    event.currentTarget.setAttribute("aria-label", show ? "隐藏密码" : "显示密码");
  });
  if (new URLSearchParams(location.search).get("expired")) {
    error.hidden = false;
    error.textContent = "会话已失效，请重新使用管理员账号登录。";
  }
  form.addEventListener("submit", async event => {
    event.preventDefault();
    submit.disabled = true;
    error.hidden = true;
    try {
      const response = await fetch("/api/login", {method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"}, body: JSON.stringify({username: form.username.value.trim(), password: password.value, enroll: form.enroll.checked})});
      if (!response.ok) {
        const pending = await response.json().catch(() => ({}));
        if (pending.label && pending.id) {
          password.value = '';
          throw new Error(`${pending.error} ${pending.label} · ${pending.ip} · ${pending.id}`);
        }
        throw new Error(response.status === 429 ? "登录尝试过于频繁，请稍后重试。" : response.status === 503 ? "账号数据暂时不可用，请稍后重试。" : "登录失败，请检查账号、密码及管理员权限。");
      }
      password.value = "";
      location.replace("/");
    } catch (cause) {
      error.textContent = cause instanceof TypeError ? "无法连接监控服务，请检查服务是否启动。" : cause.message;
      error.hidden = false;
      submit.disabled = false;
    }
  });
})();
