// Run the complete inline page with a small DOM and deterministic timers.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const fixture = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(process.argv[2], "utf8");

class Element {
  constructor(tag) {
    this.tagName = tag; this.children = []; this.parent = null;
    this.dataset = {}; this.attrs = {}; this.value = ""; this.text = "";
    this.disabled = false; this.hidden = false; this.className = "";
    this.style = {setProperty(key, value) { this[key] = value; }};
    this.classList = {
      toggle: (key, on) => {
        const values = new Set(this.className.split(" ").filter(Boolean));
        if (on) values.add(key); else values.delete(key);
        this.className = [...values].join(" ");
      },
      add: key => this.classList.toggle(key, true),
      remove: key => this.classList.toggle(key, false),
    };
  }
  set textContent(value) { this.text = String(value); this.replaceChildren(); }
  get textContent() { return this.text + this.children.map(c => c.textContent).join(""); }
  get valueAsNumber() { return this.value === "" ? NaN : Number(this.value); }
  get lastElementChild() { return this.children.at(-1); }
  append(...nodes) {
    for (let node of nodes) {
      if (typeof node === "string") { const el = new Element("#text"); el.text = node; node = el; }
      if (node.parent) node.parent.children = node.parent.children.filter(c => c !== node);
      node.parent = this; this.children.push(node);
    }
  }
  replaceChildren(...nodes) {
    for (const child of this.children) child.parent = null;
    this.children = []; this.append(...nodes);
  }
  setAttribute(key, value) {
    this.attrs[key] = String(value);
    if (key === "class") this.className = value;
    else if (key.startsWith("data-")) this.dataset[key.slice(5)] = value;
    else if (["id", "type", "name", "value", "min", "max"].includes(key)) this[key] = value;
    else if (["disabled", "hidden"].includes(key)) this[key] = true;
  }
  getAttribute(key) { return this.attrs[key] ?? null; }
  removeAttribute(key) { delete this.attrs[key]; }
  addEventListener(type, handler) { this["on" + type] = handler; }
  all() { return this.children.flatMap(c => [c, ...c.all()]); }
  matches(selector) {
    const match = selector.match(/^(?:([a-z]+)|\.([a-z-]+))?(?:\[([a-z-]+)(?:=([a-z]+))?\])?$/);
    assert.ok(match, selector);
    return (!match[1] || this.tagName === match[1])
      && (!match[2] || this.className.split(" ").includes(match[2]))
      && (!match[3] || (match[3].startsWith("data-") ? match[3].slice(5) in this.dataset
        : match[4] ? this[match[3]] === match[4] : match[3] in this.attrs));
  }
  closest(selector) { return this.matches(selector) ? this : this.parent?.closest(selector); }
  querySelectorAll(selector) {
    return this.all().filter(node => selector.split(",").some(part => {
      const pieces = part.trim().split(/\s+/);
      return node.matches(pieces.at(-1)) && (pieces.length === 1 || node.parent?.closest(pieces[0]));
    }));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
}

const document = new Element("document"), stack = [document];
const markup = source.slice(0, source.indexOf("<script>")).replace(/<style>[\s\S]*?<\/style>/g, "");
for (const token of markup.match(/<[^>]*>|[^<]+/g)) {
  if (token.startsWith("</")) { stack.pop(); continue; }
  if (!token.startsWith("<")) { stack.at(-1).text += token; continue; }
  const tag = token.match(/^<([a-z][a-z0-9]*)/i)?.[1];
  if (!tag) continue;
  const el = new Element(tag);
  for (const attr of token.slice(tag.length + 1).matchAll(/([\w-]+)(?:="([^"]*)")?/g))
    el.setAttribute(attr[1], attr[2] ?? "");
  stack.at(-1).append(el);
  if (!/\/>$/.test(token) && !["meta", "link", "input", "br", "hr"].includes(tag)) stack.push(el);
}
document.getElementById = id => document.all().find(el => el.id === id);
document.getElementsByName = name => document.all().filter(el => el.name === name);
document.createElement = tag => new Element(tag);
document.documentElement = document.querySelector("html");
document.hidden = false;
const main = document.querySelector("main");
const timers = new Map(), intervals = new Map(), requests = [];
let serial = 0;
const context = vm.createContext({
  document, console, TextEncoder, AbortController,
  performance: {now: () => 100},
  Date: class extends Date { static now() { return 1800000000000; } },
  crypto: {getRandomValues: bytes => bytes.fill(1)},
  localStorage: {getItem: () => null, setItem() {}},
  window: {matchMedia: () => ({matches: false})},
  setTimeout: (callback, delay) => { timers.set(++serial, {callback, delay}); return serial; },
  clearTimeout: id => timers.delete(id),
  setInterval: (callback, delay) => { intervals.set(++serial, {callback, delay}); return serial; },
  clearInterval: id => intervals.delete(id),
  fetch: async (path, options) => {
    requests.push({path, method: options.method, headers: {...options.headers}, body: options.body, cache: options.cache});
    const raw = requests.length === 1 ? fixture.raw : fixture.transition ?? fixture.steps?.[requests.length - 2]?.raw ?? fixture.raw;
    return {ok: fixture.ok !== false, text: async () => raw};
  },
});
// Capture the initial poll's completion and expose the existing entry points.
const script = source.match(/<script>([\s\S]*?)<\/script>/)[1].replace(
  /        poll\(\);\n      \}\)\(\);/,
  "        globalThis.driver = {call, poll, render, setScene(value) {scene = value;}}; globalThis.finished = poll();\n      })();",
);
vm.runInContext(script, context);
(async () => {
  await context.finished;
  assert.deepEqual(requests, [{path: "/api/status", method: "GET", headers: {}, body: undefined, cache: "no-store"}]);
  let disposed = false;
  if (fixture.transition) {
    assert.equal(document.getElementById("st1").textContent, "Keine Wiedergabe");
    context.driver.setScene({dispose() { disposed = true; }});
    await context.driver.poll();
    assert.equal(disposed, true, "existing preview disposed on v3 transition");
  }
  if (fixture.steps) {
    const snapshot = el => ({tag: el.tagName, text: el.text, value: el.value, attrs: el.attrs,
      disabled: el.disabled, hidden: el.hidden, className: el.className, dataset: el.dataset,
      style: Object.fromEntries(Object.entries(el.style).filter(([, value]) => typeof value !== "function")),
      children: el.children.map(snapshot)});
    const snapshots = [snapshot(main)];
    assert.equal(document.getElementById("st1").textContent, "Keine Wiedergabe");
    for (const [index, step] of fixture.steps.entries()) {
      assert.equal(await context.driver.call(step.path, step.body), true);
      assert.deepEqual(requests.at(-1), {path: step.path, method: "POST",
        headers: {"Content-Type": "application/json", "X-Farbspiel": "1", "X-Farbspiel-Op": "0101010101010101." + (index + 1)},
        body: JSON.stringify({...step.body, contract_version: 2}), cache: "no-store"});
      assert.equal(document.getElementById("st1").textContent, step.label);
      snapshots.push(snapshot(main));
    }
    console.log(JSON.stringify({requests, snapshots}));
  } else if (fixture.notice || fixture.transition) {
    assert.equal(main.children.length, 2);
    assert.equal(main.children[0].textContent, "lightycon");
    assert.equal(main.children[1].textContent, "Dieser Lichtdienst verwendet Vertrag v3. Die Lampen werden im Haus-Dashboard gesteuert.");
    assert.equal(main.children[1].getAttribute("role"), "status");
    assert.equal(main.querySelectorAll("button,input,select,form").length, 0);
    assert.equal(timers.size, 0, "preview and timeout timers stopped");
    assert.equal(intervals.size, 0, "polling interval stopped");
    document.onvisibilitychange();
    context.driver.render();
    await context.driver.poll();
    for (const path of ["/api/start", "/api/stop", "/api/settings", "/api/chosen", "/api/scenes/create"])
      assert.equal(await context.driver.call(path, {}), false);
    assert.equal(requests.length, fixture.transition ? 2 : 1, "no polling or POSTs after v3");
  } else {
    assert.equal(document.getElementById("st1").textContent, "Nicht verbunden");
    assert.equal(document.getElementById("note-t").textContent, "Der Dienst antwortet nicht. Die Seite versucht es weiter.");
    assert.ok(main.querySelectorAll("button").length > 0);
    assert.equal(intervals.size, 1, "unexpected replies keep retrying");
    await context.driver.poll();
    assert.equal(requests.length, 2);
    assert.ok(requests.every(r => r.method === "GET"));
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
