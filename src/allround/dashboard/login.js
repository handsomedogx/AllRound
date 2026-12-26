"use strict";

const code = document.getElementById("access-code");
const toggle = document.getElementById("toggle-code");
const error = document.getElementById("login-error");
const login = document.getElementById("login");
toggle.onclick = () => {
  code.type = code.type === "password" ? "text" : "password";
  toggle.textContent = code.type === "password" ? "显示" : "隐藏";
};

document.getElementById("login-form").onsubmit = async event => {
  event.preventDefault();
  if (login.disabled) return;
  login.disabled = true;
  login.textContent = "正在连接…";
  error.hidden = true;
  try {
    const response = await fetch("/api/login", {
      method: "POST", cache: "no-store", redirect: "error",
      headers: {"Content-Type": "application/json", "X-AllRound": "1", "X-AllRound-Mode": "live"},
      body: JSON.stringify({code: code.value}), signal: AbortSignal.timeout(15000),
    });
    const data = await response.json();
    if (response.ok && data.ok) {
      code.value = "";
      location.reload();
      return;
    }
    error.textContent = data.error || "登录失败，请重试。";
    code.select();
  } catch {
    error.textContent = "暂时无法连接，请确认电脑在线且远程访问已开启。";
  }
  error.hidden = false;
  login.disabled = false;
  login.textContent = "登录工作站";
};
