"use strict";
(() => {
  const form = document.querySelector("#login-form"),
    monitor =
      location.pathname === "/login" &&
      !!document.querySelector("#login-submit");
  if (!form) return;
  const el = (tag, text = "", parent = form) => {
    const n = document.createElement(tag);
    n.textContent = text;
    parent.append(n);
    return n;
  };
  const button = (title, fn) => {
    const n = el("button", title);
    n.type = "button";
    n.className = monitor ? "submit" : "btn";
    n.onclick = fn;
    return n;
  };
  const toggle = document.querySelector("#password-toggle");
  if (toggle)
    toggle.onclick = () => {
      const p = form.password;
      p.type = p.type === "password" ? "text" : "password";
      toggle.textContent = p.type === "text" ? "隐藏" : "显示";
    };
  let stage = "",
    challenge = "",
    username = "",
    renew = false,
    busy = false,
    code,
    remember,
    notice = document.querySelector("#login-error") || el("p"),
    submit = form.querySelector("[type=submit]");
  const title = document.querySelector(monitor ? "h2" : "h1");
  function finish() {
    location.replace("/");
  }
  function recover(values, next = finish) {
    form.replaceChildren();
    title.textContent = "保存一次性恢复码";
    el("p", "每个恢复码仅可使用一次。关闭后无法再次查看。");
    const text = values.join("\n");
    el("pre", text);
    button("下载恢复码", () => {
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob([text], { type: "text/plain" }));
      a.download = "ComfyUI-recovery.txt";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 2000);
    });
    button("复制恢复码", async () => {
      try {
        await navigator.clipboard.writeText(text);
      } catch {
        const range = document.createRange();
        range.selectNodeContents(form.querySelector("pre"));
        getSelection().removeAllRanges();
        getSelection().addRange(range);
      }
    });
    button("我已保存，继续", next);
  }
  function promptFactor(data) {
    stage = data.stage;
    challenge = data.challenge;
    form.replaceChildren();
    title.textContent = {
      invite: "首次绑定资格验证",
      bind: "绑定身份验证器",
      verify: "两步身份验证",
    }[stage];
    el("p", `ComfyUI · ${username}`);
    if (stage === "bind") {
      el(
        "p",
        "打开手机上的 Google Authenticator，点「+」选择「扫描二维码」，再输入手机显示的 6 位动态码。",
      );
      const canvas = el("canvas");
      const n = data.matrix.length;
      canvas.width = canvas.height = n * 4;
      const c = canvas.getContext("2d");
      c.fillStyle = "white";
      c.fillRect(0, 0, n * 4, n * 4);
      c.fillStyle = "black";
      data.matrix.forEach((row, y) =>
        [...row].forEach((v, x) => {
          if (v === "1") c.fillRect(x * 4, y * 4, 4, 4);
        }),
      );
      const details = el("details");
      el("summary", "无法扫码？手动输入设置密钥", details);
      el("code", data.secret, details);
    }
    const invite = stage === "invite";
    el(
      "label",
      invite ? "请输入管理员发放的一次性绑定码" : "输入 6 位动态验证码",
    );
    code = el("input");
    code.className = "mfa-code";
    code.required = true;
    code.autocomplete = "one-time-code";
    code.type = "text";
    code.inputMode = invite ? "text" : "numeric";
    code.maxLength = 64;
    if (stage === "verify" && !renew)
      button("使用恢复码", () => {
        code.inputMode = "text";
        code.placeholder = "一次性恢复码";
        code.value = "";
        code.focus();
      });
    if (!monitor && !invite) {
      const l = el("label");
      remember = el("input", "", l);
      remember.type = "checkbox";
      remember.checked = true;
      l.append(document.createTextNode(" 在此浏览器免二次验证（仅限普通用户，按策略生效）"));
    }
    notice = el("p");
    notice.className = "form-error";
    notice.setAttribute("role", "alert");
    submit = el(
      "button",
      invite
        ? "验证绑定码"
        : stage === "bind"
          ? "验证并完成绑定"
          : "验证并登录",
    );
    submit.type = "submit";
    submit.className = monitor ? "submit" : "btn";
    button("返回登录", () => location.reload());
    code.focus();
    code.oninput = () => {
      if (code.inputMode === "numeric")
        code.value = code.value.replace(/\s/g, "");
      if (
        !invite &&
        code.inputMode === "numeric" &&
        /^\d{6}$/.test(code.value.trim())
      )
        form.requestSubmit();
    };
  }
  form.onsubmit = async (e) => {
    e.preventDefault();
    if (busy) return;
    busy = true;
    submit.disabled = true;
    notice.hidden = true;
    try {
      if (!challenge) {
        username = form.username.value.trim();
        renew = !!form.renew?.checked;
      }
      const body = challenge
        ? {
            username,
            challenge,
            code: code.value.trim(),
            remember: remember?.checked ? "1" : "0",
          }
        : { username, password: form.password.value };
      if (renew) body.renew = "1";
      const r = await fetch(monitor ? "/api/login" : "/login", {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: monitor ? { "Content-Type": "application/json" } : {},
        body: monitor ? JSON.stringify(body) : new URLSearchParams(body),
      });
      const data = await r.json();
      if (!r.ok) throw Error(data.error || "验证失败");
      if (r.status === 202) {
        if (form.password) form.password.value = "";
        if (data.stage === "pending") {
          const pending = () => {
            form.replaceChildren();
            title.textContent = "等待设备审批";
            el("p", `请与管理员核对申请编号 ${data.device}。获批后请在此浏览器重新登录。`);
            button("重新登录", () => location.reload());
          };
          if (data.recovery) recover(data.recovery, pending);
          else pending();
          return;
        }
        promptFactor(data);
        return;
      }
      if (!monitor) localStorage.setItem("Comfy.userId", data.user_settings_id);
      if (data.recovery) recover(data.recovery);
      else finish();
    } catch (err) {
      notice.textContent = err.message;
      notice.hidden = false;
      if (code) {
        code.value = "";
        code.focus();
      }
    } finally {
      busy = false;
      submit.disabled = false;
    }
  };
})();
