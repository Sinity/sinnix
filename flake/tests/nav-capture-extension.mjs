import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

let storageHandler;
let alarmHandler;
let startupHandler;
let responseOK = true;
const requests = [];
const pending = new Map();
const alarms = new Map();
globalThis.fetch = async (url, options) => {
  requests.push({ url, payload: JSON.parse(options.body) });
  return { ok: responseOK };
};

globalThis.chrome = {
  alarms: {
    get: async name => alarms.get(name),
    create: async (name, options) => { alarms.set(name, options); },
    onAlarm: { addListener(handler) { alarmHandler = handler; } },
  },
  runtime: {
    onInstalled: { addListener() {} },
    onMessage: { addListener() {} },
    onStartup: { addListener(handler) { startupHandler = handler; } },
  },
  storage: {
    local: {
      get: async () => Object.fromEntries(pending),
      set: async changes => { for (const [key, value] of Object.entries(changes)) pending.set(key, value); },
      remove: async key => { pending.delete(key); },
    },
    onChanged: { addListener(handler) { storageHandler = handler; } },
  },
};

const [, , backgroundScript, expectedPort, contentScript] = process.argv;

await import(backgroundScript);

// Exercise the content producer separately from the background worker.
const handlers = {};
const messages = [];
const captured = [];
vm.runInNewContext(fs.readFileSync(contentScript, "utf8"), {
  document: { title: "Neutral page", addEventListener: (name, fn) => { handlers[name] = fn; } },
  location: { href: "https://source.example/" },
  chrome: {
    runtime: {
      sendMessage: (message) => { messages.push(message); return Promise.resolve(); },
    },
    storage: { local: { set: async entries => { captured.push(...Object.entries(entries)); } } },
  },
  crypto: globalThis.crypto,
  Date,
});
const anchor = { tagName: "A", href: "https://target.example/", textContent: "Target" };
let prevented = 0;
function event(isTrusted) {
  return { isTrusted, target: anchor, button: 1,
    preventDefault: () => { prevented++; }, stopPropagation() {} };
}
for (const kind of ["click", "auxclick"]) handlers[kind](event(false));
assert.equal(messages.length, 0);
assert.equal(captured.length, 0);
assert.equal(prevented, 0);
handlers.click(event(true));
handlers.auxclick(event(true));
// A middle click is recorded like any other and left to open its tab.
assert.equal(messages.length, 0);
assert.equal(captured.length, 2);
assert.equal(captured[0][1].trigger, "click");
assert.equal(captured[1][1].trigger, "middle-click");
assert.equal(prevented, 0);

const [key, payload] = captured[0];
assert.match(payload.capture_id, /^[a-f0-9]{32}$/);
assert.equal(key, `link:${payload.capture_id}`);
assert.notEqual(captured[1][0], key);
pending.set(key, payload);
responseOK = false;
storageHandler({ [key]: { newValue: payload } }, "local");
await new Promise(resolve => setImmediate(resolve));
assert.equal(pending.get(key), payload);
assert.equal(alarms.get("retry-links").delayInMinutes, 1);
const firstAttempt = requests.at(-1);
assert.equal(firstAttempt.url, `http://127.0.0.1:${expectedPort}/v1/link-event`);
responseOK = true;
alarms.delete("retry-links");
await alarmHandler({ name: "retry-links" });
assert.equal(pending.has(key), false);
assert.deepEqual(requests.at(-1), firstAttempt);

// A click still queued when the browser stopped is sent after a restart.
responseOK = false;
pending.set(key, payload);
storageHandler({ [key]: { newValue: payload } }, "local");
await new Promise(resolve => setImmediate(resolve));
await import(`${backgroundScript}?restart`);
responseOK = true;
await startupHandler();
assert.deepEqual(requests.at(-1), firstAttempt);
assert.equal(pending.has(key), false);
