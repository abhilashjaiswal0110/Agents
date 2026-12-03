const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

class Element {
  constructor(tag = "div") {
    this.tag = tag;
    this.children = [];
    this.style = {};
    this.value = "";
    this.checked = false;
  }
  appendChild(child) { this.children.push(child); return child; }
  remove() { this.removed = true; }
  get options() { return this.children; }
  setAttribute(name, value) { this[name] = value; }
  querySelectorAll() { return this.children.filter(child => child.tag === "button"); }
  set value(value) { this._value = String(value); }
  get value() { return this._value; }
  set textContent(value) { this.text = value; this.children = []; }
  get textContent() { return this.text || ""; }
}

async function setup(fetchSession = async () => ({ ok: true, json: async () => ({ signedIn: false }) })) {
  const elements = Object.fromEntries(["log", "text", "form", "signin", "who", "app", "agent"].map(
    id => [id, new Element()]
  ));
  const send = new Element("button");
  const document = {
    getElementById: id => elements[id],
    querySelector: () => send,
    createElement: tag => new Element(tag),
    createTextNode: text => ({ textContent: text }),
  };
  const context = vm.createContext({
    document, URL, TextDecoder, window: { open() {} }, location: {},
    fetch: fetchSession,
  });
  const html = fs.readFileSync(path.join(__dirname, "..", "app", "static", "index.html"), "utf8");
  vm.runInContext(html.match(/<script>([\s\S]*?)<\/script>/)[1], context);
  await new Promise(resolve => setImmediate(resolve));
  return { context, elements };
}

test("card defaults and unsupported actions are handled safely", async () => {
  const { context } = await setup();
  const submissions = [];
  const card = context.renderCard({
    body: [
      { type: "Input.Number", id: "count", value: 0 },
      { type: "Input.Toggle", id: "enabled", value: "yes", valueOn: "yes", valueOff: "no" },
    ],
    actions: [{ type: "Action.ShowCard" }, { type: "Action.Submit", title: "Submit" }],
  }, data => submissions.push(data));
  assert.equal(card.children[0].value, "0");
  assert.equal(card.children[1].children[0].checked, true);
  assert.equal(card.children[2].children.length, 1);
  card.children[2].children[0].onclick();
  assert.equal(submissions[0].count, "0");
  assert.equal(submissions[0].enabled, "yes");
});

test("multi-select card inputs retain and submit selected values", async () => {
  const { context } = await setup();
  let submitted;
  const card = context.renderCard({
    body: [{ type: "Input.ChoiceSet", id: "choices", label: "Choose", isMultiSelect: true, value: "a,c",
      choices: [{ value: "a", title: "A" }, { value: "b", title: "B" }, { value: "c", title: "C" }] }],
    actions: [{ type: "Action.Submit", title: "Submit" }],
  }, data => { submitted = data; });
  assert.equal(card.children[0].multiple, true);
  assert.equal(card.children[0]["aria-label"], "Choose");
  assert.equal(card.children[0].children[0].selected, true);
  assert.equal(card.children[0].children[1].selected, false);
  assert.equal(card.children[0].children[2].selected, true);
  await card.children[1].children[0].onclick();
  assert.equal(submitted.choices, "a,c");
});

test("stale card outcomes do not show warnings in the new chat", async () => {
  const { context, elements } = await setup();
  let resolve;
  const card = context.renderCard({ actions: [{ type: "Action.Submit", title: "Submit" }] },
    () => new Promise(done => { resolve = done; }));
  const pending = card.children[0].children[0].onclick();
  vm.runInContext("chatGeneration++", context);
  resolve("uncertain");
  await pending;
  assert.equal(elements.log.children.length, 0);
});

test("suggested actions stay disabled unless safely rejected", async () => {
  const { context, elements } = await setup();
  let resolve;
  context.fetch = () => new Promise(done => { resolve = done; });
  context.addBot({ suggestedActions: [{ type: "imBack", title: "Yes", value: "approve" }] });
  const button = elements.log.children[0].children[0].children[0];
  const pending = button.onclick();
  assert.equal(button.disabled, true);
  resolve({ ok: false, status: 422, json: async () => ({ detail: "Invalid" }) });
  await pending;
  assert.equal(button.disabled, false);
});

test("initialization failure shows a retry option", async () => {
  const { elements } = await setup(async () => ({ ok: false }));
  assert.equal(elements.signin.hidden, false);
  assert.match(elements.signin.children[0].textContent, /retry/);
  assert.equal(elements.signin.children[1].textContent, "Reload");
});

test("only rejected card submissions can be retried", async () => {
  const { context, elements } = await setup();
  let outcome = "rejected";
  const card = context.renderCard({ actions: [{ type: "Action.Submit", title: "Submit" }] },
    async () => outcome);
  const button = card.children[0].children[0];
  await button.onclick();
  assert.equal(button.disabled, false);
  outcome = "uncertain";
  await button.onclick();
  assert.equal(button.disabled, true);
  assert.match(elements.log.children[0].textContent, /status is unknown/);
});

test("stream distinguishes rejected and uncertain submission outcomes", async () => {
  const { context } = await setup();
  context.fetch = async () => ({ ok: false, status: 422, json: async () => ({ detail: "Invalid" }) });
  assert.equal(await context.stream("/api/chat/action", {}), "rejected");
  context.fetch = async () => ({ ok: false, status: 502, json: async () => ({ detail: "Failed" }) });
  assert.equal(await context.stream("/api/chat/action", {}), "uncertain");
  let first = true;
  context.fetch = async () => ({ ok: true, body: { getReader: () => ({ read: async () => {
    if (!first) return { done: true };
    first = false;
    return { done: false, value: new TextEncoder().encode('{"type":"error","text":"Failed"}\n{"type":"done"}\n') };
  } }) } });
  assert.equal(await context.stream("/api/chat/action", {}), "uncertain");
});

test("suggested action sends its value rather than its title", async () => {
  const { context, elements } = await setup();
  let sent;
  context.fetch = async (url, options) => {
    sent = JSON.parse(options.body);
    return { ok: true, body: { getReader: () => ({ read: async () => ({ done: true }) }) } };
  };
  vm.runInContext('conversationId = "conversation"', context);
  context.addBot({ suggestedActions: [{ type: "imBack", title: "Yes", value: "approve" }] });
  elements.log.children[0].children[0].children[0].onclick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(sent.text, "approve");
});

test("messageBack preserves its text and value; links reject unsafe schemes", async () => {
  const { context, elements } = await setup();
  let sent;
  const opened = [];
  context.window.open = url => opened.push(url);
  context.fetch = async (url, options) => {
    sent = JSON.parse(options.body);
    return { ok: true, body: { getReader: () => ({ read: async () => ({ done: true }) }) } };
  };
  context.addBot({ suggestedActions: [
    { type: "messageBack", title: "Approve", text: "proceed", value: { decision: "yes" } },
    { type: "openUrl", title: "Unsafe", value: "javascript:alert(1)" },
    { type: "openUrl", title: "Safe", value: "https://example.com/" },
  ] });
  const buttons = elements.log.children[0].children[0].children;
  buttons[0].onclick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(sent.text, "proceed");
  assert.equal(sent.value.decision, "yes");
  buttons[1].onclick();
  buttons[2].onclick();
  assert.deepEqual(opened, ["https://example.com/"]);
});

test("later agent selection wins over a stale start response", async () => {
  const { context } = await setup();
  const requests = [];
  context.fetch = () => new Promise(resolve => requests.push(resolve));
  const first = context.startConversation("main");
  const second = context.startConversation("m365");
  requests[1]({ ok: true, json: async () => ({ conversationId: "new", messages: [] }) });
  await second;
  requests[0]({ ok: true, json: async () => ({ conversationId: "old", messages: [] }) });
  await first;
  assert.equal(vm.runInContext("conversationId", context), "new");
});

test("old streams cannot append messages after an agent switch", async () => {
  const { context, elements } = await setup();
  let finishRead;
  context.fetch = async () => ({
    ok: true,
    body: { getReader: () => ({ read: () => new Promise(resolve => { finishRead = resolve; }) }) },
  });
  const pending = context.stream("/api/chat/message", {});
  await new Promise(resolve => setImmediate(resolve));
  vm.runInContext("chatGeneration++", context);
  finishRead({ done: false, value: new TextEncoder().encode('{"type":"message","text":"old"}\n') });
  await pending;
  assert.equal(elements.log.children.some(item => item.className === "msg bot"), false);
});
