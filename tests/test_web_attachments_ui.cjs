// Offline dashboard fixture. No real network requests, files or device operations.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8");

class Element {
  children = [];
  add(option) { this.append(option); }
  get options() { return this.children; }
  dataset = {};
  classList = {toggle() {}, remove() {}, add() {}};
  value = "";
  listeners = {};
  addEventListener(name, handler) { (this.listeners[name] ??= []).push(handler); }
  focus() {}
  setAttribute(key, value) { this[key] = value; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  querySelector() { return new Element(); }
  querySelectorAll() { return []; }
}
class FileReader {
  async readAsDataURL(file) {
    this.result = "data:;base64," + Buffer.from(await file.arrayBuffer()).toString("base64");
    this.onload();
  }
}
const elements = {};
const $ = id => elements[id] ??= new Element();
$("file-picker").accept = read("index.html").match(/id="file-picker"[^>]*accept="([^"]+)"/)[1];
const document = Object.assign(new Element(), {
  body: new Element(), getElementById: $, createElement: () => new Element(), createElementNS: () => new Element(),
});
const context = vm.createContext({
  document, window: new Element(), location: {hash: "#new", protocol: "http:"}, history: {replaceState() {}},
  Option: class { constructor(text, value) { Object.assign(this, {text, value}); } },
  URL, File, FileReader, AbortController, AbortSignal, setTimeout() {}, clearTimeout() {},
  fetch: () => new Promise(() => {}), // Leave the startup poll pending.
});
const run = source => vm.runInContext(source, context);
run(read("app.js"));
run("ready = supportsUploads = true; refresh = async () => {}; controls()");

async function check() {
  const originalFetch = context.fetch;
  const getElementById = document.getElementById;
  document.getElementById = id => id.startsWith("screenshot-") ? null : getElementById(id);
  let requested;
  context.fetch = async (path, options) => {
    requested = {path, options};
    return {ok: true, json: async () => ({screenshot: "data:image/jpeg;base64,abcd"})};
  };
  const shot = run("phoneScreenshot('turn1', 12)");
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requested.path, "/api/tasks/turn1/events/12/screenshot");
  assert.equal(requested.options.headers["X-AllRound"], "1");
  assert.equal(shot.children[0].src, "data:image/jpeg;base64,abcd");
  assert.equal(shot.disabled, false);
  shot.onclick();
  document.getElementById = getElementById;
  context.fetch = originalFetch;
  // The independent viewer survives switching back to a Windows draft.
  run("renderDestination()");
  assert.equal($("mirror").hidden, false);
  assert.equal($("mirror-play").disabled, true);
  run("updateMirrorDevices({devices:[{serial:'A', state:'device'}]})");
  assert.equal($("mirror-serial").value, "A");
  run("renderMirror('A'); mirror.playing = true; renderDestination()");
  assert.equal(run("mirror.playing"), true);
  assert.equal($("mirror-serial").disabled, false);
  assert.equal(run("destination().target"), "windows");
  const sent = [];
  let closed = 0;
  context.socket = {readyState: 1, send: msg => sent.push(JSON.parse(msg)), close: () => closed++};
  $("mirror-image").hasPointerCapture = () => false;
  run("mirror.socket = socket; mirror.pointer = 7; screenCanvas.width = 360; screenCanvas.height = 720");
  document.hidden = true;
  for (const handler of document.listeners.visibilitychange) handler();
  document.hidden = false;
  for (const handler of document.listeners.visibilitychange) handler();
  $("mirror-toggle").onclick();
  assert.deepEqual(sent, [[3, 0, 0, 360, 720]]);
  assert.equal(run("mirror.playing && mirror.socket === socket"), true);
  assert.equal(closed, 0);
  run("renderMirror('B')");
  assert.equal(closed, 1);
  assert.equal(run("mirror.playing"), false);
  assert.equal($("mirror-serial").value, "B");
  assert.equal($("mirror-serial").disabled, true);
  run("renderDestination()");
  const prompt = $("prompt"), picker = $("file-picker"), list = $("file-list");
  const image = new File(["abc"], "image.png", {type: "image/png"});
  const text = new File(["hello"], "说明.txt");
  const drop = files => $("composer").ondrop({dataTransfer: {files}, preventDefault() {}});
  const paste = () => prompt.onpaste({clipboardData: {files: [image]}, preventDefault() {}});
  for (const files of [
    [new File(["x"], "bad.exe")], [new File([], "empty.txt")], [text, text],
    Array(6).fill(text), [text, {name: "large.pdf", size: 16 * 1024 * 1024}],
  ]) {
    drop(files);
    assert.equal(list.children.length, 0);
  }
  picker.files = [text];
  picker.onchange();
  paste();
  paste();
  assert.deepEqual(list.children.map(item => item.title), ["说明.txt", "image.png", "image (2).png"]);
  assert.equal($("submit").disabled, true);
  list.children[2].children.at(-1).onclick();
  $("new-target").onchange({target: {value: "android"}});
  assert.equal(run("destination().target"), "windows");
  run("select('other')");
  assert.equal(list.children.length, 0);
  run("select('')");
  assert.equal(list.children.length, 2);

  prompt.value = "检查附件";
  let body;
  context.fetch = async (url, opts) => {
    assert.equal(url, "/api/tasks");
    body = JSON.parse(opts.body);
    return {ok: false, json: async () => ({error: "队列已满"})};
  };
  const submit = () => run('post("/api/tasks", {text: promptBox.value, ...destination()})');
  await submit();
  assert.deepEqual(body.attachments, [{name: "说明.txt", data: "aGVsbG8="}, {name: "image.png", data: "YWJj"}]);
  assert.equal(list.children.length, 2);
  assert.equal(prompt.value, "检查附件");
  context.fetch = async () => ({ok: true, json: async () => ({conversation_id: "sent"})});
  await submit();
  assert.equal(list.children.length, 0);
  assert.equal(prompt.value, "");
  const row = run('turn({text: "任务", status: "completed", created_at: 0, attachments: [{name: "资料.pdf", size: 8}]})');
  assert.equal(row.children[1].children[0].title, "资料.pdf");

  // Navigating away during upload must not reattach a successfully sent file.
  run("select('')");
  drop([text]);
  prompt.value = "再检查";
  const sending = submit();
  run("select('other')");
  prompt.value = "另一条草稿";
  await sending;
  assert.equal(prompt.value, "另一条草稿");
  run("select('')");
  assert.equal(list.children.length, 0);
  assert.equal(prompt.value, "");
  const devices = [{serial: "X", state: "unauthorized"}, {serial: "A", state: "device"},
    {serial: "B", state: "device"}];
  context.workRequest = async () => ({devices});
  await $("new-target").onchange({target: {value: "android"}});
  assert.equal(run("destination()?.serial"), "A");
  context.workRequest = async () => ({devices, default_serial: "B"});
  await $("new-refresh").onclick();
  assert.equal(run("destination()?.serial"), "B");
  $("new-phone").value = "A";
  $("new-phone").onchange();
  await $("new-refresh").onclick();
  assert.equal(run("destination()?.serial"), "A");
  devices.splice(1, 1);
  await $("new-refresh").onclick();
  assert.equal(run("destination()"), null);

  run(`modelSession = {activeId: "1", profiles: [
    {id:"1", model:"first", base_url:"https://a.invalid", has_token:true},
    {id:"2", model:"second", base_url:"https://b.invalid", has_token:true}
  ]}; selectProfile("1")`);
  $("model-token").value = "draft-key";
  $("model-form").oninput({target:$("model-token")});
  context.confirm = () => false;
  $("model-profile").onchange({target:{value:"2"}});
  assert.equal($("model-profile").value, "1");
  context.confirm = () => true;
  $("model-profile").onchange({target:{value:"2"}});
  assert.equal($("model-token").value, "");
  assert.equal($("model-id").value, "second");
  assert.equal($("model-save").textContent, "启用模型");
  $("profile-add").onclick();
  assert.equal($("model-url").value, "");
  assert.equal(run("modelSession.hasToken"), false);
}
check().catch(error => { console.error(error); process.exitCode = 1; });
