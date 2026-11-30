// Page-level drill against a running server (default http://127.0.0.1:8080).
// Requires Node 20+ and `npm install jsdom` in this directory:
//   cd tests && npm install jsdom && node ui_drill.mjs http://127.0.0.1:8080
//
// It renders the real page in jsdom, executes the real static/app.js, and
// drives the operator workflow: teardown, admission rejection, a delayed Job
// list while flipping the interface offline and reporting volume cleanup, the
// untrusted late response, relisting after recovery, and final deletion.
import { JSDOM } from "jsdom";

const BASE = (process.argv[2] || "http://127.0.0.1:8080").replace(/\/$/, "");

const failures = [];
const check = (label, cond, detail = "") => {
  console.log(`[${cond ? "PASS" : "FAIL"}] ${label}${detail ? " — " + detail : ""}`);
  if (!cond) failures.push(label);
};
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

await fetch(BASE + "/api/reset", { method: "POST" });

const page = await fetch(BASE + "/");
const html = await page.text();
// The script tag is evaluated manually below so the test controls timing.
const pageHtml = html.replace(/<script[^>]*app\.js[^>]*><\/script>/, "");
const appJs = await (await fetch(BASE + "/static/app.js")).text();

const dom = new JSDOM(pageHtml, {
  url: BASE + "/",
  runScripts: "dangerously",
  pretendToBeVisual: true,
  beforeParse(window) {
    window.fetch = (url, opts) => fetch(new URL(url, BASE), opts);
    window.Element.prototype.scrollIntoView = () => {};
  },
});
const { window } = dom;
const document = window.document;
window.eval(appJs);
await sleep(400);

const $ = (selector) => document.querySelector(selector);
const text = (selector) => ($(selector)?.textContent || "").trim();
const click = (selector) =>
  $(selector).dispatchEvent(new window.MouseEvent("click", { bubbles: true }));

check("页面标题渲染", document.title.includes("清退演练"), document.title);
check("初始阶段为运行中", text("#phase-text") === "运行中", text("#phase-text"));
check("初始剩余资源 3 个", text("#resource-total") === "3 个剩余", text("#resource-total"));
check("初始扩展接口在线", text("#extension-text").includes("在线"), text("#extension-text"));
check("初始阻塞原因：未开始", text("#blocker-list").includes("尚未进入清退"), text("#blocker-list"));

click("#start-teardown");
await sleep(500);
check("点击开始清退后阶段为清退中", text("#phase-text") === "清退中", text("#phase-text"));
check("ConfigMap 已清空", text("#cm-count") === "0", text("#cm-count"));
check(
  "带终结器的作业等待卷清理",
  text("#job-list").includes("等待模拟卷清理完成"),
  text("#job-list").slice(0, 120)
);

const form = $("#admission-form");
form.elements.name.value = "late-config";
form.dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
await sleep(400);
check(
  "清退期间新建被拒绝并提示",
  text("#admission-result").startsWith("拒绝：") &&
    text("#admission-result").includes("正在清退"),
  text("#admission-result")
);

// Delayed list; flip the interface offline and report cleanup mid-flight.
$("#list-delay").value = "4000";
click("#list-jobs");
await sleep(300);
check(
  "延迟列举显示进行中",
  $("#pending-lists").textContent.includes("作业列举进行中"),
  $("#pending-lists").textContent
);
check("列举按钮在等待期间仍可用", $("#list-jobs").disabled === false);

const t0 = Date.now();
click("#extension-toggle");
await sleep(400);
check(
  "等待中可切换接口离线",
  text("#extension-text").includes("离线") && Date.now() - t0 < 2000,
  text("#extension-text")
);
check("离线后作业显示待核", text("#job-list").includes("待核"), text("#job-list").slice(0, 160));
check(
  "阻塞原因出现扩展接口失联",
  text("#blocker-list").includes("扩展接口失联"),
  text("#blocker-list")
);

const cleanupButton = [...document.querySelectorAll("#job-list button")].find((button) =>
  button.textContent.includes("报告卷清理")
);
check("离线时仍有卷清理按钮", Boolean(cleanupButton));
cleanupButton?.dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
await sleep(500);
check(
  "等待中可报告卷清理完成",
  text("#job-list").includes("已报告卷清理完成"),
  text("#job-list").slice(0, 200)
);

await sleep(4600);
check(
  "迟到回包被标记为不可信",
  $("#pending-lists").textContent.includes("回包不可信"),
  $("#pending-lists").textContent
);
check(
  "列举回包判定为不可信",
  text("#last-observation").includes("不可信"),
  text("#last-observation").replace(/\s+/g, " ")
);
check("命名空间仍未删除", !text("#namespace-state").includes("已删除"), text("#namespace-state"));
check(
  "尝试删除被阻塞并提示原因",
  !$("#attempt-delete").disabled && text("#attempt-delete").includes("尝试删除"),
  text("#attempt-delete")
);

click("#extension-toggle");
await sleep(500);
check("接口恢复在线", text("#extension-text").includes("在线"), text("#extension-text"));
check("恢复后仍提示需要重新列举", text("#blocker-list").includes("重新列举"), text("#blocker-list"));

$("#list-delay").value = "1000";
click("#list-jobs");
await sleep(1800);
check("可信空列表后命名空间已删除", text("#namespace-state").includes("已删除"), text("#namespace-state"));
check("剩余资源归零", text("#resource-total") === "0 个剩余", text("#resource-total"));
check("闸门显示 ConfigMap 已清空", $("#gate-configmaps").classList.contains("ok"));
check("闸门显示作业已清空", $("#gate-jobs").classList.contains("ok"), text("#gate-jobs"));
check("事件日志包含命名空间删除", text("#event-log").includes("已删除"));

// 清退依据面板：删除时采用的可信空列表（请求编号、起止时间、generation）。
const evidenceText = text("#evidence-body");
check(
  "清退依据展示请求编号/起止时间/generation",
  evidenceText.includes("请求编号") &&
    evidenceText.includes("请求开始") &&
    evidenceText.includes("回包时间") &&
    evidenceText.includes("generation") &&
    evidenceText.includes("可信"),
  evidenceText.replace(/\s+/g, " ")
);
const evidenceId = $("#evidence-body .mono")?.textContent || "";
check("清退依据记录了非空请求编号", Boolean(evidenceId), evidenceId);

// 完成后把扩展接口切离线：作业闸门必须保持“已确认清空”，依据保留。
click("#extension-toggle");
await sleep(500);
check("完成后接口状态照实显示离线", text("#extension-text").includes("离线"), text("#extension-text"));
check(
  "完成后切离线，作业闸门仍为已确认清空",
  $("#gate-jobs").classList.contains("ok") && text("#gate-jobs").includes("已确认清空"),
  text("#gate-jobs")
);
check("完成后切离线无阻塞原因", text("#blocker-list").includes("清退完成"), text("#blocker-list"));
check(
  "刷新依据在离线后仍保留同一请求编号",
  text("#evidence-body").includes(evidenceId),
  evidenceId
);

// 离线时列举应失败（503），页面照实提示。
click("#list-jobs");
await sleep(600);
check("离线时列举失败并提示", $("#pending-lists").textContent.includes("列举失败"), $("#pending-lists").textContent);
check("最近一次列举仍显示上一条可信判定", text("#last-observation").includes("可信"), text("#last-observation"));

// 恢复在线后发起一次会被打断的延迟列举：迟到回包不可信，但结论与依据不变。
click("#extension-toggle");
await sleep(500);
check("接口恢复在线后状态照实显示在线", text("#extension-text").includes("在线"), text("#extension-text"));
$("#list-delay").value = "4000";
click("#list-jobs");
await sleep(400);
click("#extension-toggle");
await sleep(400);
click("#extension-toggle");
await sleep(4600);
check(
  "清退后的迟到回包标记为不可信",
  text("#last-observation").includes("不可信"),
  text("#last-observation").replace(/\s+/g, " ")
);
check(
  "迟到回包后命名空间仍显示已删除",
  text("#namespace-state").includes("已删除"),
  text("#namespace-state")
);
check(
  "作业闸门保持已确认清空，未回退为无法核验",
  $("#gate-jobs").classList.contains("ok") && text("#gate-jobs").includes("已确认清空"),
  text("#gate-jobs")
);
check(
  "清退依据未被迟到回包替换",
  text("#evidence-body").includes(evidenceId),
  evidenceId
);

// 再做一次即时可信列举：接口切换/列举照常可用，依据仍不替换。
$("#list-delay").value = "0";
click("#list-jobs");
await sleep(600);
check("清退后即时列举照常完成", text("#last-observation").includes("可信"), text("#last-observation"));
check("清退依据保持原请求编号", text("#evidence-body").includes(evidenceId), evidenceId);

// 模拟值班员刷新网页：重新加载页面与脚本后，依据仍可核对。
const dom2 = new JSDOM(pageHtml, {
  url: BASE + "/",
  runScripts: "dangerously",
  pretendToBeVisual: true,
  beforeParse(window) {
    window.fetch = (url, opts) => fetch(new URL(url, BASE), opts);
    window.Element.prototype.scrollIntoView = () => {};
  },
});
dom2.window.eval(appJs);
await sleep(500);
const text2 = (selector) =>
  (dom2.window.document.querySelector(selector)?.textContent || "").trim();
check("刷新后仍显示已删除", text2("#phase-text") === "已删除", text2("#phase-text"));
check(
  "刷新后清退依据仍可核对且请求编号一致",
  text2("#evidence-body").includes(evidenceId) && text2("#evidence-body").includes("generation"),
  text2("#evidence-body").replace(/\s+/g, " ")
);
check(
  "刷新后作业闸门保持已确认清空",
  text2("#gate-jobs").includes("已确认清空"),
  text2("#gate-jobs")
);
check(
  "刷新后最近一次列举照实显示可信判定",
  text2("#last-observation").includes("可信"),
  text2("#last-observation")
);
dom2.window.close();

// 重置后只显示新一轮状态。
click("#reset-drill");
await sleep(500);
check("重置后阶段为运行中", text("#phase-text") === "运行中", text("#phase-text"));
check("重置后剩余资源恢复为 3 个", text("#resource-total") === "3 个剩余", text("#resource-total"));
check(
  "重置后清退依据清空",
  text("#evidence-body").includes("尚无清退依据"),
  text("#evidence-body")
);
check("重置后最近列举面板回到尚未列举", text("#last-observation").includes("尚未列举"), text("#last-observation"));
check("重置后扩展接口在线", text("#extension-text").includes("在线"), text("#extension-text"));

window.close();
console.log();
if (failures.length) {
  console.log(`共 ${failures.length} 项未通过：${failures.join("、")}`);
  process.exit(1);
}
console.log("页面级检查全部通过。");
