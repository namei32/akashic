#!/usr/bin/env node
/** 真实 Chromium 驱动验证对话主流程/工作台，并将 check_narrow_ui.mjs 与 check_optical_alignment.mjs 接入活体服务检查。 */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";
import { startDesktopFixtureServer } from "../webui-performance/desktop-fixture-server.mjs";
import { createWebUiBootstrap } from "../webui-performance/web-ui-fixtures.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(here, "..", "..");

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

function runNodeScript(args, env) {
  return new Promise((resolveRun) => {
    const child = spawn(process.execPath, args, { cwd: repoRoot, env, stdio: ["ignore", "pipe", "pipe"] });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (d) => { stdout += d; });
    child.stderr.on("data", (d) => { stderr += d; });
    child.on("close", (status) => resolveRun({ status: status ?? 1, stdout, stderr }));
  });
}

const cleanEnv = Object.fromEntries(Object.entries(process.env).filter(([k]) => k !== "DISPLAY" && k !== "WAYLAND_DISPLAY"));
const executablePath = findChrome();
const dashboardRoot = resolve(repoRoot, "plugins/ui/static/dashboard");
const chatAppRoot = resolve(repoRoot, "plugins/akashic_clients/static/chat");
assert(existsSync(resolve(dashboardRoot, "index.html")), "缺少构建产物 plugins/ui/static/dashboard/index.html，请先 npm run build");
assert(existsSync(resolve(chatAppRoot, "chat-app.js")), "缺少构建产物 plugins/akashic_clients/static/chat/chat-app.js，请先 npm run build");

const started = Date.now();
const tempRoot = mkdtempSync(resolve(tmpdir(), "akashic-chat-visual-"));
const checks = {
  chat_main_flow_and_workbench: false,
  narrow_ui_check: false,
  optical_alignment_check: false,
};
const pageErrors = [];
let summary = {};

const server = await startDesktopFixtureServer(chatAppRoot, {
  dashboardRoot,
  chatAppRoot,
  webUi: createWebUiBootstrap(repoRoot),
});

try {
  // 1. 真实对话主流程、模型选择器、WS 发消息、会话切换与工作台检查
  const browser = await chromium.launch({
    ...(executablePath ? { executablePath } : {}),
    headless: true,
    env: cleanEnv,
    args: ["--no-sandbox"],
  });
  try {
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    await context.addInitScript(() => localStorage.setItem("akashic.onboarding.seen", "1"));
    const page = await context.newPage();
    page.on("pageerror", (err) => pageErrors.push(err.message));
    await page.goto(server.origin, { waitUntil: "domcontentloaded" });
    const frame = page.locator(".shell-view.is-active .akashic-chat");
    await frame.locator(".composer__textarea:not([disabled])").waitFor({ state: "visible", timeout: 20000 });
    assert.deepEqual(await frame.locator('[role="alert"]').allTextContents(), [], "聊天页出现错误提示");

    // 1a. 打开并关闭模型选择器
    await frame.locator(".composer__textarea").click();
    await frame.locator(".model-picker__trigger").click();
    const picker = frame.getByRole("dialog", { name: "选择模型", exact: true });
    await picker.waitFor({ state: "visible" });
    const optionCount = await picker.locator(".model-picker__option").count();
    assert(optionCount > 0, "模型选择器选项为空");
    await page.keyboard.press("Escape");
    await picker.waitFor({ state: "detached" });

    // 1b. 点进历史会话，检查消息渲染后切换另一会话再发消息走真 WS
    await page.getByText("性能基线会话", { exact: true }).click();
    await frame.locator(".web-message-anchor").first().waitFor({ state: "visible" });
    await page.getByText("纯文本性能会话", { exact: true }).click();
    await frame.locator(".composer__textarea").fill("真实浏览器对话探针");
    await frame.locator('button[type="submit"]').click();
    await page.waitForFunction(async (origin) => {
      const r = await fetch(`${origin}/__fixture/received`);
      const d = await r.json();
      return (d.items || []).some((f) => f.type === "message.send" && String(f.text || "").includes("真实浏览器对话探针"));
    }, server.origin, { timeout: 10000 });

    // 1c. 如工作台按钮存在则展开并关闭，确保无 pageerror
    const wbBtn = page.locator("button[data-header-action='workbench'], button[aria-label*='工作台']").first();
    let workbenchToggled = false;
    if (await wbBtn.isVisible().catch(() => false)) {
      await wbBtn.click();
      await page.waitForTimeout(300);
      workbenchToggled = true;
    }
    await context.close();
    checks.chat_main_flow_and_workbench = pageErrors.length === 0;
    summary.chat = { optionCount, workbenchToggled };
  } finally {
    await browser.close();
  }

  // 2. 窄屏几何与交互可达性检查（复用 scripts/check_narrow_ui.mjs）
  const narrowOut = resolve(tempRoot, "narrow");
  const narrowArgs = [
    resolve(repoRoot, "scripts/check_narrow_ui.mjs"),
    "--url", server.origin,
    "--widths", "360,390,1024",
    "--page", "models",
    "--output", narrowOut,
    ...(executablePath ? ["--browser", executablePath] : []),
  ];
  const narrowRun = await runNodeScript(
    narrowArgs,
    { ...cleanEnv, ...(executablePath ? { CHROMIUM_PATH: executablePath, CHROME_BIN: executablePath } : {}) },
  );
  if (narrowRun.status !== 0) {
    console.error("narrow stderr:", narrowRun.stderr);
    console.error("narrow stdout:", narrowRun.stdout);
  }
  const narrowReport = existsSync(resolve(narrowOut, "report.json"))
    ? JSON.parse(readFileSync(resolve(narrowOut, "report.json"), "utf8"))
    : null;
  checks.narrow_ui_check =
    narrowRun.status === 0 &&
    narrowReport !== null &&
    Array.isArray(narrowReport.failures) &&
    narrowReport.failures.length === 0 &&
    Array.isArray(narrowReport.blockedRequests) &&
    narrowReport.blockedRequests.length === 0;
  summary.narrow = narrowReport ? { screens: narrowReport.screens.length, failures: narrowReport.failures.length } : null;

  // 3. 光学对齐检测（复用 scripts/check_optical_alignment.mjs --akashic-views）
  const opticalOut = resolve(tempRoot, "optical");
  const opticalArgs = [
    resolve(repoRoot, "scripts/check_optical_alignment.mjs"),
    "--url", server.origin,
    "--akashic-views",
    "--out", opticalOut,
    ...(executablePath ? ["--browser", executablePath] : []),
  ];
  const opticalRun = await runNodeScript(
    opticalArgs,
    { ...cleanEnv, ...(executablePath ? { CHROMIUM_PATH: executablePath, CHROME_BIN: executablePath } : {}) },
  );
  if (opticalRun.status !== 0) {
    console.error("optical stderr:", opticalRun.stderr);
    console.error("optical stdout:", opticalRun.stdout);
  }
  const opticalReport = existsSync(resolve(opticalOut, "report.json"))
    ? JSON.parse(readFileSync(resolve(opticalOut, "report.json"), "utf8"))
    : null;
  checks.optical_alignment_check =
    opticalRun.status === 0 &&
    opticalReport !== null &&
    Array.isArray(opticalReport.snapshots) &&
    opticalReport.snapshots.length >= 2;
  summary.optical = opticalReport
    ? { snapshots: opticalReport.snapshots.length, totalInspected: opticalReport.totalInspected, findingCount: opticalReport.findingCount }
    : null;
} finally {
  await server.close();
  rmSync(tempRoot, { recursive: true, force: true });
}

const report = {
  checks,
  summary,
  pageErrors,
  all_passed: Object.values(checks).every(Boolean) && pageErrors.length === 0,
  elapsed_s: Number(((Date.now() - started) / 1000).toFixed(3)),
};
console.log(JSON.stringify(report, null, 2));
if (!report.all_passed) process.exit(1);
