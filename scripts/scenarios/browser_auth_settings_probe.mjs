#!/usr/bin/env node
/** 真实 Chromium 驱动验证 web_auth 登录/改密/会话吊销/票据登录、Onboarding 引导与声明式 plugin_settings 持久化。 */
import assert from "node:assert/strict";
import { existsSync, readdirSync } from "node:fs";
import { resolve } from "node:path";
import { parseArgs } from "node:util";
import { chromium } from "playwright-core";

const { values } = parseArgs({
  options: {
    url: { type: "string" },
    "initial-password": { type: "string" },
    ticket: { type: "string" },
  },
});

const baseUrl = values.url;
const initialPassword = values["initial-password"];
const ticket = values.ticket;
assert(baseUrl && initialPassword && ticket, "缺少 --url / --initial-password / --ticket");

function findChrome() {
  for (const cand of [process.env.CHROMIUM_PATH, process.env.CHROME_BIN, "/opt/google/chrome/chrome", "/usr/bin/chromium"]) {
    if (cand && existsSync(cand)) return cand;
  }
  const cacheRoot = resolve(process.env.HOME || "", ".cache/ms-playwright");
  if (existsSync(cacheRoot)) {
    for (const entry of readdirSync(cacheRoot).sort().reverse()) {
      const bin = resolve(cacheRoot, entry, "chrome-linux64/chrome");
      if (existsSync(bin)) return bin;
    }
  }
  return undefined;
}

const checks = {
  unauthenticated_guard_and_public_health: false,
  wrong_password_and_initial_login_forces_change: false,
  password_change_revokes_other_session_and_enters_dashboard: false,
  onboarding_and_plugin_settings_persistence: false,
  logout_and_one_time_ticket_login: false,
  zero_page_errors: false,
};

const pageErrors = [];
const started = Date.now();
const executablePath = findChrome();
const browser = await chromium.launch({
  ...(executablePath ? { executablePath } : {}),
  headless: true,
  args: ["--no-sandbox"],
});

try {
  // 1. 未登录门禁与公共健康接口
  const healthRes = await fetch(`${baseUrl}/api/chat/health`).catch((e) => ({ status: 0, error: String(e) }));
  const unauthApi = await fetch(`${baseUrl}/api/dashboard/plugin_settings/forms`, { headers: { Accept: "application/json" } });
  const unauthJson = await unauthApi.json().catch(() => ({}));
  assert.equal(unauthApi.status, 401);
  assert.equal(unauthJson.code, "unauthorized");

  const ctx1 = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const page1 = await ctx1.newPage();
  page1.on("pageerror", (err) => pageErrors.push(`ctx1:${err.message}`));
  await page1.goto(`${baseUrl}/`, { waitUntil: "domcontentloaded" });
  await page1.waitForURL(/\/_auth\/login/);
  await page1.locator("#login").waitFor({ state: "visible" });
  checks.unauthenticated_guard_and_public_health = healthRes.status !== 401 && healthRes.status !== 403;

  // 2. 错密码提示 + 初始密码登录强制跳改密
  await page1.fill("#username", "akashic");
  await page1.fill("#password", "wrong-password-123");
  await page1.click('#login button[type="submit"]');
  await page1.locator("#login .msg").filter({ hasText: /不对|次数/ }).waitFor({ state: "visible" });

  await page1.fill("#password", initialPassword);
  await page1.click('#login button[type="submit"]');
  await page1.locator("#change").waitFor({ state: "visible" });
  const mustChangeState = await page1.evaluate(async () => (await fetch("/_auth/state")).json());
  const blockedDuringChange = await page1.evaluate(async () => {
    const r = await fetch("/api/dashboard/plugin_settings/forms", { headers: { Accept: "application/json" } });
    return { status: r.status, body: await r.json().catch(() => ({})) };
  });
  checks.wrong_password_and_initial_login_forces_change =
    mustChangeState.signedIn === true &&
    mustChangeState.mustChange === true &&
    blockedDuringChange.status === 403 &&
    blockedDuringChange.body?.code === "password_change_required";

  // 3. 第二设备登录后，第一设备改密立即吊销旧会话并进入 Dashboard
  const ctx2 = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const page2 = await ctx2.newPage();
  page2.on("pageerror", (err) => pageErrors.push(`ctx2:${err.message}`));
  await page2.goto(`${baseUrl}/_auth/login`, { waitUntil: "domcontentloaded" });
  await page2.fill("#password", initialPassword);
  await page2.click('#login button[type="submit"]');
  await page2.locator("#change").waitFor({ state: "visible" });

  // 过短密码被拦截后改为 10+ 字符强密码
  await page1.fill("#new1", "short");
  await page1.fill("#new2", "short");
  await page1.evaluate(() => { document.getElementById("new1").removeAttribute("minlength"); });
  await page1.click('#change button[type="submit"]');
  await page1.locator("#change .msg").filter({ hasText: /10/ }).waitFor({ state: "visible" });

  const newPass = "akashic-probe-pass-2026";
  await page1.fill("#new1", newPass);
  await page1.fill("#new2", newPass);
  await page1.click('#change button[type="submit"]');
  await page1.waitForURL((url) => !url.pathname.startsWith("/_auth"));
  await page1.locator(".shell-root, .shell-workspace, #root").first().waitFor({ state: "visible" });

  const ctx2State = await page2.evaluate(async () => (await fetch("/_auth/state")).json());
  const oldPwRetry = await page2.evaluate(async (pw) => {
    const r = await fetch("/_auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: "akashic", password: pw }),
    });
    return r.status;
  }, initialPassword);
  await ctx2.close();
  checks.password_change_revokes_other_session_and_enters_dashboard =
    ctx2State.signedIn === false && oldPwRetry === 401;

  // 4. 新手引导流程 + 插件设置修改、脏检查拦截与重载持久化
  const surface = page1.locator("dialog.onboarding-surface[open]");
  await surface.waitFor({ state: "visible", timeout: 15000 });
  const startBtn = surface.getByRole("button", { name: "开始", exact: true });
  await startBtn.waitFor({ state: "visible" });
  await startBtn.click();
  const skipBtn = surface.getByRole("button", { name: "稍后再说", exact: true });
  await skipBtn.waitFor({ state: "visible" });
  await skipBtn.click();
  await surface.waitFor({ state: "detached" });

  // 打开插件设置页（#plugin-settings 直接进入 declared forms 卡片）
  await page1.evaluate(() => { window.location.hash = "plugin-settings"; });
  const panel = page1.locator("dialog.shell-settings-dialog[open]");
  await panel.waitFor({ state: "visible" });
  const noteInput = panel.locator('.declared-form input[name="note"]');
  await noteInput.waitFor({ state: "visible", timeout: 15000 });
  await noteInput.fill("probe-saved-2026");

  // 验证未保存修改关闭时触发离开确认弹窗
  await panel.getByRole("button", { name: "关闭设置", exact: true }).click();
  const dirtyDialog = page1.locator("dialog.config-dialog[open]");
  await dirtyDialog.waitFor({ state: "visible" });
  await dirtyDialog.getByRole("button", { name: "继续编辑", exact: true }).click();
  await dirtyDialog.waitFor({ state: "detached" });

  // 提交保存并等待配置回执生效
  await panel.locator('.declared-form button[type="submit"]').click();
  await panel.locator('.declared-form [role="status"]').filter({ hasText: /配置已生效|已开启/ }).waitFor({ state: "visible", timeout: 20000 });

  await page1.reload({ waitUntil: "domcontentloaded" });
  await page1.evaluate(() => { window.location.hash = "plugin-settings"; });
  await panel.waitFor({ state: "visible" });
  await noteInput.waitFor({ state: "visible", timeout: 15000 });
  const persistedNote = await noteInput.inputValue();
  checks.onboarding_and_plugin_settings_persistence = persistedNote === "probe-saved-2026";

  // 5. 退出登录与一次性票据登录（及重放拒绝）
  const logoutRes = await page1.evaluate(async () => (await fetch("/_auth/logout", { method: "POST" })).status);
  await page1.goto(`${baseUrl}/`, { waitUntil: "domcontentloaded" });
  await page1.waitForURL(/\/_auth\/login/);
  await ctx1.close();

  const ctx3 = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const page3 = await ctx3.newPage();
  page3.on("pageerror", (err) => pageErrors.push(`ctx3:${err.message}`));
  await page3.goto(`${baseUrl}/_auth/login#t=${encodeURIComponent(ticket)}`, { waitUntil: "domcontentloaded" });
  await page3.waitForURL((url) => !url.pathname.startsWith("/_auth"));
  await page3.locator(".shell-root, .shell-workspace, #root").first().waitFor({ state: "visible" });
  const replayTicket = await page3.evaluate(async (t) => {
    const r = await fetch("/_auth/ticket", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ticket: t }),
    });
    return r.status;
  }, ticket);
  await ctx3.close();
  checks.logout_and_one_time_ticket_login = logoutRes === 200 && replayTicket === 401;
  checks.zero_page_errors = pageErrors.length === 0;
} finally {
  await browser.close();
}

const report = {
  checks,
  pageErrors,
  all_passed: Object.values(checks).every(Boolean),
  elapsed_s: Number(((Date.now() - started) / 1000).toFixed(3)),
};
console.log(JSON.stringify(report, null, 2));
if (!report.all_passed) process.exit(1);
