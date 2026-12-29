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
  let managedAsset = '',
    stage = "",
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
    form.onsubmit = submitFactor;
    stage = data.stage;
    challenge = data.challenge;
    form.replaceChildren();
    title.textContent = {
      invite: "首次绑定资格验证",
      bind: "绑定身份验证器",
      verify: "两步身份验证",
    }[stage];
    el("p", `ComfyUI · ${username}${managedAsset ? " · " + managedAsset : ""}`);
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
    if (stage === "verify" && !renew && !managedAsset)
      button("使用恢复码", () => {
        code.inputMode = "text";
        code.placeholder = "一次性恢复码";
        code.value = "";
        code.focus();
      });
    if (!monitor && !invite && !passkey) {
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
  const passkey = form.hasAttribute('data-passkey');
  const reasons = {
    registration_unavailable:'账号或电脑已有登记。换机请联系管理员重置登录凭据。',
    approval_required:'审批状态已变化，请刷新后重试。',
    original_mfa_required:'请使用原 Google 验证器的 6 位动态码。若验证器丢失，请联系管理员单独核身。',
    device_bound_required:'此凭据支持云端同步，请联系管理员确认本机认证器。',
    invalid_employee:'请检查姓名和用户名格式。',
    challenge_expired:'验证已过期，请刷新页面重新开始。',
    invalid_passkey:'无法验证本机凭据，请重新登录。',
    request_limit:'申请次数较多，请稍后再试。',
  };
  async function passkeyApi(body) {
    const response = await fetch('/am/passkey', {cache:'no-store', ...(body ? {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)
    } : {})});
    const data = await response.json();
    if (!response.ok) throw Error(reasons[data.error] || data.error || '请求失败');
    return data;
  }
  async function ceremony(purpose, otp) {
    const create = purpose === 'register';
    const parse = create ? 'parseCreationOptionsFromJSON' : 'parseRequestOptionsFromJSON';
    if (!window.PublicKeyCredential?.[parse] || !PublicKeyCredential.prototype.toJSON)
      throw Error('当前浏览器不支持所需的通行密钥接口，请使用新版浏览器。');
    const {ticket,options} = await passkeyApi({action:'begin',purpose,code:otp});
    const publicKey = PublicKeyCredential[parse](options);
    const credential = await navigator.credentials[create ? 'create' : 'get']({publicKey});
    const data = await passkeyApi({action:'complete',purpose,ticket,credential:credential.toJSON()});
    if (create) return deviceScreen();
    promptFactor(data);
  }
  function deviceError(error) {
    notice.textContent = error.name === 'NotAllowedError' ? '本机验证已取消或超时，请重试。' : error.message;
    notice.hidden = false;
  }
  async function deviceScreen() {
    const info = await passkeyApi();
    username = info.username || '';
    form.replaceChildren();
    const action = (text, fn) => {
      submit = el('button', text);
      submit.className = 'btn';
      submit.type = 'submit';
      form.onsubmit = async event => {
        event.preventDefault();
        if (busy) return;
        busy = submit.disabled = true;
        notice.hidden = true;
        try { await fn(); } catch(e) { deviceError(e); }
        finally { busy = submit.disabled = false; }
      };
    };
    el('p', `公司设备 · ${info.asset}`);
    if (info.state === 'device') {
      managedAsset = info.asset;
      title.textContent = '正在核对设备授权';
      notice = el('p'); notice.setAttribute('role','alert');
      promptFactor(await passkeyApi({action:'device'}));
      return;
    }
    if (info.state === 'active') {
      title.textContent = '员工登录';
      el('p', `${username} · 请先完成本机验证，再输入 Google 动态码。`);
      action('使用本机身份登录', () => ceremony('login'));
    } else if (info.state === 'approved') {
      title.textContent = '申请已通过';
      el('p', `请确认账号 ${username} 属于本人，并在 ${new Date(info.until*1000).toLocaleTimeString()} 前完成绑定。`);
      if (info.confirm_mfa) {
        const box = el('div'); box.className = 'form-field';
        el('label','原 Google 验证器动态码',box).htmlFor = 'rebind-code';
        const otp = el('input','',box);
        otp.id = 'rebind-code'; otp.type = 'text'; otp.required = true;
        otp.inputMode = 'numeric'; otp.pattern = '[0-9]{6}'; otp.maxLength = 6;
        otp.autocomplete = 'one-time-code';
        el('p','请本人输入原账号的动态码。重绑后登录时，请等待下一组新动态码。');
        action('验证并重新绑定', () => {
          const value = otp.value;
          otp.value = '';
          return ceremony('register',value);
        });
      } else action('创建本机通行密钥', () => ceremony('register'));
    } else if (info.state === 'pending') {
      title.textContent = '等待管理员审批';
      el('p', `${username} · 请与管理员核对设备和申请编号 ${info.id}。审批后在这台电脑上继续。`);
      action('刷新审批状态', deviceScreen);
    } else {
      title.textContent = '申请员工账户';
      if (info.state !== 'new') el('p', ({expired:'上一次申请已过期。',rejected:'上一次申请未获批准。',reset:'登录凭据已重置，请填写原用户名。'})[info.state]);
      const field = (id, label, length) => {
        const box = el('div'); box.className = 'form-field';
        el('label',label,box).htmlFor = id;
        const input = el('input','',box);
        input.id = id; input.type = 'text'; input.required = true; input.maxLength = length;
        return input;
      };
      const employee = field('employee','员工姓名',48);
      const account = field('username','用户名',32);
      account.pattern = '[A-Za-z][A-Za-z0-9_]{2,31}';
      el('p','用户名以英文字母开头，支持字母、数字和下划线，共 3 至 32 位。');
      action('提交注册申请',async () => {
        await passkeyApi({action:'apply',username:account.value.trim(),employee:employee.value.trim()});
        await deviceScreen();
      });
    }
    notice = el('p'); notice.setAttribute('role','alert');
  }
  if (passkey) {
    form.onsubmit = e => e.preventDefault();
    deviceScreen().catch(deviceError);
  } else form.onsubmit = submitFactor;
  async function submitFactor(e) {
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
      if (passkey) {
        const data = await passkeyApi({action:'mfa',challenge,code:body.code});
        if (data.stage === 'pending') {
          form.replaceChildren();
          title.textContent = '等待浏览器审批';
          el('p',`请与管理员核对浏览器编号 ${data.device}。`);
          button('重新登录', () => location.reload());
          if (data.recovery) recover(data.recovery, () => location.reload());
          return;
        }
        localStorage.setItem('Comfy.userId',data.user_settings_id);
        if (data.recovery) recover(data.recovery); else finish();
        return;
      }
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
