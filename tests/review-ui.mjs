// Run with node tests/review-ui.mjs. No browser, network or third-party packages.
import { readFileSync } from "node:fs";

const shell = readFileSync("src/spotter/assets/shell.html", "utf8");
const inject = readFileSync("src/spotter/assets/inject.js", "utf8");

function check(ok, description) {
  if (!ok) throw new Error(description);
}

// Minimal DOM for the actual sidebar handlers. Resolve each request manually.
class Element {
  children = [];
  dataset = {};
  style = {};
  value = "";
  events = {};
  classList = { toggle() {}, add() {}, remove() {} };
  set innerHTML(html) { this.children = []; }
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  addEventListener(type, fn) { this.events[type] = fn; }
  all() { return [this, ...this.children.flatMap(child => child.all())]; }
}

const elements = {};
const get = id => elements[id] ??= new Element();
const document = { getElementById: get, createElement: () => new Element(), addEventListener() {} };
const window = new Element();
window.__SPOTTER_BOOTSTRAP__ = { channelToken: "test" };
let finish, payload;
function fetch(url, options) {
  payload = JSON.parse(options.body);
  return new Promise(resolve => {
    finish = (status, batch) => resolve({ status, ok: status === 200, json: () => ({ batch }), text: () => "error" });
  });
}
const launch = new Function("window", "document", "EventSource", "fetch", "setTimeout",
  shell.split("<script>").at(-1).split("</script>")[0]);
launch(window, document, Element, fetch, () => {});
const port = new Element();
port.start = port.postMessage = () => {};
window.events.message({
  source: get("artifact").contentWindow, ports: [port],
  data: { type: "spotter:handshake", _spotterChannel: "test" }
});
const emit = (type, data = {}) => port.events.message({ data: { type: "spotter:" + type, ...data } });
const note = comment => emit("add_annotation", { payload: { kind: "text", comment } });
const find = cls => get("draftsList").all().filter(el => el.className === cls);
const type = (editor, value) => { editor.value = value; editor.events.input(); };

emit("ready", { revision: "v1" });
note("8");
note("keep");
find("card-comment")[0].events.dblclick();
type(find("card-edit-area")[0], "18");
get("langBtn").events.click();
check(find("card-edit-area")[0].value === "18", "language switch lost the edit");
find("card-comment")[0].events.dblclick();
check(find("card-edit-area")[0].value === "18", "switching cards lost the edit");
find("card-edit-area")[1].events.keydown({ key: "Escape" });
check(find("card-comment")[0].textContent === "keep", "cancel did not restore the note");

let expected = "18";
for (const action of ["sendBtn", "approveBtn"]) {
  const input = get("generalInput");
  input.value = "first";
  const pending = get(action).events.click();
  check(payload.annotations[0].comment === expected, "active edit was not submitted");
  if (action === "approveBtn") check(payload.revision === "v1", "missing revision");
  input.value = "second";
  find("card-comment")[0].events.dblclick();
  expected += " more";
  type(find("card-edit-area")[0], expected);
  note("new");
  finish(200);
  await pending;
  check(input.value === "second", "new text was cleared");
  check(find("card-edit-area")[0].value === expected, "editor disappeared");
  check(find("card-comment").length === 1 && find("card-comment")[0].textContent === "new",
    "unchanged submitted notes should be removed while new ones remain");
}

const stale = get("approveBtn").events.click();
finish(409);
await stale;
check(get("approveBtn").disabled, "approval enabled before updated document was ready");
check(get("generalInput").value === "second" && find("card-comment").length === 2,
  "conflict lost the draft");

// Use the exact choice helpers from the injected script on independent form owners.
new Function(inject); // Parse the complete script as well.
const helpers = inject.slice(inject.indexOf("  const interactedGroups"), inject.indexOf("  function emitChoices"));
const { collectChoices, uncheckChoiceTargets, findMatchingChoiceInput } = new Function(
  "document", "host", "normalizeText",
  helpers + "\nreturn { collectChoices, uncheckChoiceTargets, findMatchingChoiceInput };"
)(document, { contains: () => false }, s => s);
document.forms = [{ id: "top" }, {}, {}];
const inputs = document.forms.map(form => ({
  form, type: "radio", name: "color", checked: true, value: "red",
  dataset: { spotterLabel: "Red", spotterQuestion: "Color" },
  hasAttribute: key => key === "data-spotter-choice", closest: () => null
}));
document.querySelectorAll = () => inputs;
const choices = collectChoices();
check(new Set(choices.map(c => c.key)).size === 3, "form keys collided");
uncheckChoiceTargets(inputs, choices[1]);
check(inputs[0].checked && !inputs[1].checked && inputs[2].checked, "wrong group cleared");
check(findMatchingChoiceInput(inputs, choices[2]) === inputs[2], "wrong form restored");
emit("ready", { revision: "v2" });
emit("choices", { choices });
const approved = get("approveBtn").events.click();
check(new Set(payload.choices.map(c => c.form_id)).size === 3, "form IDs lost in approval");
const next = { ...choices[0], value: "blue", label: "Blue" };
emit("choices", { choices: [next, ...choices.slice(1)], changedKey: next.key, changedChoice: next });
finish(200);
await approved;
check(get("choicesCount").textContent === "1", "a new selection was cleared during approval");

// A submitted batch is a snapshot. A later draft must never enter its history.
const sent = [
  { kind: "text", heading: "Storage", quote: "seven days", selector: "#days", comment: "Why?" },
  { kind: "element", heading: "Backup", quote: "Diagram", selector: "#flow", comment: "<add table>" }
];
for (const item of sent) emit("add_annotation", { payload: item });
get("generalInput").value = "Ready?";
const sending = get("sendBtn").events.click();
note("next draft");
const batch = { kind: "feedback", ...payload, ts: 42 };
finish(200, batch);
await sending;
const entries = () => get("activityBody").all().filter(el => el.className === "history-entry");
function checkHistory() {
  const rows = entries();
  check(rows.length === 3, "missing message or annotations");
  check(rows[0].children.at(-1).textContent === "Ready?", "missing general text");
  sent.forEach((item, i) => {
    const [source, quote, comment] = rows[i + 1].children;
    check(source.textContent.includes(item.heading) &&
      source.textContent.includes(i ? "Inspect" : "Note"), "missing source");
    check(quote.textContent === item.quote && comment.textContent === item.comment, "wrong note");
  });
}
checkHistory();
check(find("card-comment").length === 1, "sent notes remained editable");
const again = get("sendBtn").events.click();
check(payload.annotations.length === 1 && payload.annotations[0].comment === "next draft",
  "history was resubmitted");
finish(500);
await again;
checkHistory();
check(find("card-comment").length === 1, "failed request cleared draft");
window.__SPOTTER_BOOTSTRAP__.sentHistory = [batch];
launch(window, document, Element, fetch, () => {});
checkHistory();
let jump;
port.postMessage = msg => { jump = msg; };
window.events.message({
  source: get("artifact").contentWindow, ports: [port],
  data: { type: "spotter:handshake", _spotterChannel: "test" }
});
entries()[1].events.click();
check(jump.selector === "#days" && jump.original.quote === "seven days" && jump.scrollIntoView,
  "history click lost its source");
const historyTarget = new Function("document", "findNearestHeading",
  inject.slice(inject.indexOf("  function normalizeText"), inject.indexOf("  function isMeaningfulSvgGroup")) +
  inject.slice(inject.indexOf("  function historyTarget"), inject.indexOf("  function renderPins")) +
  "return historyTarget;")(document, el => el.heading);
const source = { innerText: "Keep for seven days.", heading: "Storage" };
document.querySelectorAll = () => [source];
check(historyTarget(jump.selector, jump.original) === source, "matching text not found");
source.innerText = "Keep for six days.";
check(!historyTarget(jump.selector, jump.original), "stale selector matched another quote");
source.innerText = "Diagram";
source.heading = "Backup";
check(historyTarget("#flow", sent[1]) === source, "element not found");
document.querySelectorAll = () => [source, source];
check(!historyTarget("#flow", sent[1]), "ambiguous selector was accepted");
