// Copyright 2026 Xiaotian Qiu.
// SPDX-License-Identifier: Apache-2.0

"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { JSDOM } = require("jsdom");

const html = readFileSync(join(__dirname, "..", "scripts", "web_ui.html"), "utf8");
const wait = () => new Promise(resolve => setImmediate(resolve));
const message = (seq, text) => ({ seq, text, sender: "alpha", kind: "chat" });

function fixture(context) {
  let events;
  const dom = new JSDOM(html, {
    runScripts: "dangerously",
    url: "https://warroom.invalid",
    beforeParse(window) {
      window.EventSource = class extends window.EventTarget {
        constructor() { super(); events = this; }
        close() {}
      };
      window.fetch = async path => ({ json: async () => path.startsWith("/api/file")
        ? {ok: true, content: "preview text\nsecond line"} : {ok: true, rooms: []} });
    }
  });
  const win = dom.window;
  context.after(async () => { await wait(); win.close(); });
  const query = selector => win.document.querySelector(selector);
  win.selectRoom("first");
  const stream = query("#chat-stream");
  const snap = {
    room: {room_id: "one", title: "one", leader: "alpha", seats: {alpha: {role: "leader", harness: "mock"}}},
    issues: [{id: "ISS-001", title: "sample", files: ["first.js"], severity: "P1", status: "OPEN", kind: "bug"}],
    messages: [message(1, "select this ISS-001"), message(2, "```js\nconst x = 1;\n```")],
    live: {seats: {alpha: {state: "running", activity: "one", preview: "live"}}}, locks: {}
  };
  const hidden = () => query("#workbench").classList.contains("mode-kanban");
  let top = 0;
  Object.defineProperties(stream, {
    scrollHeight: {get: () => hidden() ? 0 : 1200 + 100 * stream.querySelectorAll(".chat-card").length},
    clientHeight: {get: () => hidden() ? 0 : 300},
    scrollTop: {
      get: () => hidden() ? 0 : top,
      set: value => { top = Math.max(0, Math.min(value, stream.scrollHeight - stream.clientHeight)); }
    }
  });
  const send = () => events.dispatchEvent(new win.MessageEvent("snapshot", {data: JSON.stringify(snap)}));
  const markdown = text => {
    const node = win.document.createElement("div");
    node.innerHTML = win.renderMarkdown(text);
    return node;
  };
  return {win, query, markdown, stream, snap, send};
}

test("sse: live-only snapshots preserve selection, scroll, preview and other regions", async context => {
  const {win, query, stream, snap, send} = fixture(context);
  send();
  query(".issue-ref-tag").click();
  query(".preview-file-btn").click();
  await wait();
  const selectors = [".chat-card", ".code-block", ".file-viewer", ".drawer-body", ".live-stream-card",
    ".live-stream-card .pulse-dot", ".issue-card", ".seat-pill-card", ".mention-chip", ".progress-bar"];
  const originals = selectors.map(query);
  assert.ok(originals.every(Boolean));
  stream.scrollTop = 112;
  query(".drawer-body").scrollTop = 96;
  query(".file-viewer").scrollLeft = 30;
  query(".code-block").scrollLeft = 83;
  const selected = win.getSelection();
  const range = win.document.createRange();
  const text = query(".chat-card p").firstChild;
  range.setStart(text, 0);
  range.setEnd(text, 6);
  selected.addRange(range);
  for (let n = 0; n < 20; n++) {
    snap.live.seats.alpha.preview = "part " + n;
    snap.live.seats.alpha.recent_steps = [{summary: String(n)}];
    send();
  }
  selectors.forEach((selector, index) => assert.ok(query(selector) === originals[index], selector));
  assert.equal(query(".live-preview").textContent, "part 19");
  assert.equal(query(".drawer-body").scrollTop, 96);
  assert.equal(query(".code-block").scrollLeft, 83);
  assert.equal(stream.scrollTop, 112);
  assert.equal(selected.toString(), "select");
  assert.equal(query("#jump-latest").hidden, true);
  snap.issues[0].status = "CLAIMED";
  send();
  assert.ok(query(".file-viewer") === originals[2]);
  assert.equal(query(".file-viewer").scrollLeft, 30);
  assert.equal(query(".drawer-body").scrollTop, 96);
  assert.match(query(".drawer-head").textContent, /CLAIMED/);
});

test("sse: append, count once, jump, follow only near bottom, respect opt-out", context => {
  const {query, stream, snap, send} = fixture(context);
  send();
  const first = query(".chat-card");
  stream.scrollTop = 100;
  snap.messages.push(message(3, "new"), message(4, "next"));
  send();
  send();
  assert.equal(stream.scrollTop, 100);
  assert.ok(first === query(".chat-card"));
  assert.match(query("#jump-latest").textContent, /^2 new messages/);
  query("#jump-latest").click();
  assert.equal(stream.scrollTop, stream.scrollHeight - stream.clientHeight);
  assert.ok(query("#jump-latest").hidden);
  stream.scrollTop = stream.scrollHeight - stream.clientHeight - 79;
  const reading = stream.scrollTop;
  send();
  assert.equal(stream.scrollTop, reading);
  snap.messages.push(message(5, "near"));
  send();
  assert.equal(stream.scrollTop, stream.scrollHeight - stream.clientHeight);
  query("#autoscroll-cb").checked = false;
  const oldTop = stream.scrollTop;
  snap.messages.push(message(6, "off"));
  send();
  assert.equal(stream.scrollTop, oldTop);
  assert.match(query("#jump-latest").textContent, /^1 new message ↓$/);
});

test("sse: filters, changed content and room switch do not reuse stale rows or drawer", context => {
  const {win, query, stream, snap, send} = fixture(context);
  send();
  const first = query(".chat-card");
  query(".issue-card").click();
  snap.messages[1].text = "updated";
  snap.messages.push({...message(3, "notice"), kind: "system"});
  snap.live.seats.alpha.state = "idle";
  send();
  assert.ok(first === query(".chat-card"));
  assert.match(stream.textContent, /updated/);
  assert.equal(query(".live-stream-card"), null);
  query('[data-cfilter="milestones"]').click();
  assert.equal(query(".chat-card"), null);
  query('[data-cfilter="all"]').click();
  win.selectRoom("second");
  send();
  assert.ok(first !== query(".chat-card"));
  assert.equal(query(".drawer-body"), null);
});

test("markdown: literal tokens in prose, code spans and fences", context => {
  const {markdown} = fixture(context);
  const literal = "@@CODEBLOCK_999@@ @@INLINECODE_0@@ @@CODEBLOCK_0@@";
  const doc = markdown(literal + "\n`" + literal + "`\n```\n" + literal + "\n```");
  assert.equal(doc.querySelector("p").textContent, literal);
  assert.equal(doc.querySelector(".inline-code").textContent, literal);
  assert.equal(doc.querySelector("pre code").textContent, literal + "\n");
});

test("markdown: CRLF, info, unclosed fence, nested lists and start", context => {
  const {markdown} = fixture(context);
  const code = "# heading\r\n  - spaces  \r\n1. list\r\n";
  const doc = markdown("```python  title=x  \r\n" + code + "```\r\n1. first\n  - sub\n\n2. second\n\nend\n7. seventh");
  assert.equal(doc.querySelector("pre code").textContent, code);
  assert.equal(doc.querySelector(".code-actions span").textContent, "python");
  assert.equal(doc.querySelectorAll("ol:first-of-type > li").length, 2);
  assert.equal(doc.querySelector("ol > li > ul li").textContent, "sub");
  assert.equal(doc.querySelectorAll("ol")[1].start, 7);
  assert.equal(markdown("~~~js\n  # x\n1. text").querySelector("code").textContent, "  # x\n1. text");
  assert.equal(markdown("_未填写详细描述_").querySelector("em").textContent, "未填写详细描述");
});

test("markdown: table, links and escaped untrusted content", context => {
  const {markdown} = fixture(context);
  const doc = markdown("| A | B |\n| --- | :---: |\n| 1 | 2 |\n[site](https://example.org/ISS-001)\n" +
    "<script>unsafe()</script>\n<img src=x onerror=unsafe()>\n[x](javascript:unsafe())");
  assert.equal(doc.querySelectorAll(".table-scroll tbody td").length, 2);
  assert.equal(doc.querySelectorAll("a").length, 1);
  assert.ok(doc.querySelector("a").relList.contains("noopener"));
  assert.equal(doc.querySelector("script,img,[onerror]"), null);
  assert.match(doc.textContent, /<script>/);
});

test("markdown: isolated failure and working drawer, long code controls", async context => {
  const {win, query, snap, send} = fixture(context);
  const render = win.renderMarkdown;
  win.renderMarkdown = source => {
    if (source === "<bad>") throw new Error("fixture");
    return render(source);
  };
  snap.messages.unshift(message(0, "<bad>"));
  const code = "some long text\n".repeat(22);
  snap.messages[2].text = "```txt\n" + code + "```";
  send();
  assert.equal(query(".plain-fallback").textContent, "<bad>");
  assert.equal(query("bad"), null);
  query(".issue-card").click();
  assert.match(query(".drawer-body em").textContent, /No detailed description/);
  const expand = query("[data-code=expand]");
  expand.click();
  assert.equal(expand.getAttribute("aria-expanded"), "true");
  let copied;
  win.navigator.clipboard = { writeText: async text => { copied = text; } };
  query("[data-code=copy]").click();
  await wait();
  assert.equal(copied, code);
});

for (const mode of ["following", "reading", "opted out"]) {
  test("sse: hidden chat restores " + mode + " across repeated snapshots", context => {
    const {win, query, stream, snap, send} = fixture(context);
    send();
    if (mode === "reading") stream.scrollTop = 88;
    if (mode === "opted out") query("#autoscroll-cb").click();
    stream.dispatchEvent(new win.Event("scroll"));
    const before = stream.scrollTop;
    query('[data-mode="kanban"]').click();
    assert.equal(stream.clientHeight, 0);
    stream.scrollTop = 0;
    stream.dispatchEvent(new win.Event("scroll"));
    snap.messages.push(message(3, "one"));
    send();
    snap.messages.push(message(4, "two"));
    send();
    send();
    query('[data-mode="split"]').click();
    const jump = query("#jump-latest");
    if (mode === "following") {
      assert.equal(stream.scrollTop, stream.scrollHeight - stream.clientHeight);
      assert.ok(jump.hidden);
    } else {
      assert.equal(stream.scrollTop, before);
      assert.equal(jump.hidden, false);
      assert.match(jump.textContent, /^2 new messages/);
      jump.click();
      assert.equal(stream.scrollTop, stream.scrollHeight - stream.clientHeight);
    }
    snap.messages.push(message(5, "visible"));
    send();
    assert.equal(jump.hidden, mode !== "opted out");
  });
}

test("sse: first snapshot while hidden follows on reveal; room switch drops old unread", context => {
  const {win, query, stream, snap, send} = fixture(context);
  query('[data-mode="kanban"]').click();
  send();
  query('[data-mode="chat"]').click();
  assert.equal(stream.scrollTop, stream.scrollHeight - stream.clientHeight);
  stream.scrollTop = 61;
  stream.dispatchEvent(new win.Event("scroll"));
  query('[data-mode="kanban"]').click();
  snap.messages.push(message(3, "other room"));
  send();
  win.selectRoom("second");
  send();
  query('[data-mode="split"]').click();
  assert.ok(query("#jump-latest").hidden);
  assert.equal(stream.scrollTop, stream.scrollHeight - stream.clientHeight);
});

test("markdown: globs, multiplication and Unicode identifiers stay literal", context => {
  const {markdown} = fixture(context);
  const samples = ["支持 *.py 和 *.md", "2 * 3 * 4", "变量_count_未初始化",
    "2*3*4", "前*值*后", "前_count_", "_count_后", "x *a * z", "x * b* z"];
  for (const source of samples) {
    const doc = markdown(source);
    assert.equal(doc.textContent, source);
    assert.equal(doc.querySelector("em"), null);
  }
  assert.equal(markdown("(*强调*) 与 _说明_").querySelectorAll("em").length, 2);
});

test("markdown: formatted references, mentions and code remain interactive and isolated", context => {
  const {markdown, snap, send, query} = fixture(context);
  for (const marker of ["**", "*", "_"]) {
    const doc = markdown(marker + "ISS-003 @alpha `x_y * ISS-002 @beta`" + marker);
    const formatted = doc.querySelector(marker === "**" ? "strong" : "em");
    assert.equal(formatted.querySelector(".issue-ref-tag").dataset.iss, "ISS-003");
    assert.equal(formatted.querySelector(".mention-tag").textContent, "@alpha");
    assert.equal(formatted.querySelector("code").textContent, "x_y * ISS-002 @beta");
    assert.equal(formatted.querySelectorAll("code *").length, 0);
    const invalid = markdown(marker + "<img src=x onerror=unsafe()> [x](javascript:unsafe())" + marker);
    assert.equal(invalid.querySelector("img,script,[onerror],a[href]"), null);
  }
  snap.messages[0].text = "**ISS-001**";
  send();
  query("strong .issue-ref-tag").click();
  assert.match(query(".drawer-head").textContent, /ISS-001/);
});

test("i18n: English default UI and live EN / 中文 locale toggle", context => {
  const {win, query, send} = fixture(context);
  send();
  assert.equal(win.document.documentElement.lang, "en");
  assert.equal(query("#run-loop-btn").textContent, "▶ Run Loop");
  assert.match(query("#progress-box").textContent, /Issue Convergence/);
  query("#lang-btn").click();
  assert.equal(win.document.documentElement.lang, "zh-CN");
  assert.equal(query("#run-loop-btn").textContent, "▶ 推进讨论");
  assert.match(query("#progress-box").textContent, /工单收敛进度/);
  query("#lang-btn").click();
  assert.equal(win.document.documentElement.lang, "en");
});
