// Drive the real page under a minimal DOM. Replies are produced by the real
// controller in test_farbspiel.py, and every emitted request is compared to it.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const fixture = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(process.argv[2], "utf8");
const code = source.slice(source.indexOf("        function validStatus("), source.indexOf("        function check(name, value)"));

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.parent = null;
    this.dataset = {}; this.value = ""; this.type = ""; this.attrs = {};
    this.disabled = false; this.hidden = false;
  }
  set textContent(value) { this.text = String(value); this.replaceChildren(); }
  get textContent() { return (this.text || "") + this.children.map(c => c.textContent).join(""); }
  get valueAsNumber() { return this.value === "" ? NaN : Number(this.value); }
  append(...nodes) {
    for (const node of nodes) { node.remove(); node.parent = this; this.children.push(node); }
  }
  replaceChildren(...nodes) { for (const child of this.children) child.parent = null; this.children = []; this.append(...nodes); }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this); this.parent = null; }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  removeAttribute(key) { delete this.attrs[key]; }
  all() { return this.children.flatMap(c => [c, ...c.all()]); }
  querySelectorAll(selector) {
    return this.all().filter(node => selector.split(",").some(part => {
      const match = part.trim().match(/^([a-z]+)?(?:\[([a-z-]+)(?:=([a-z]+))?\])?$/);
      assert.ok(match, part);
      return (!match[1] || node.tagName === match[1].toUpperCase())
        && (!match[2] || (match[2] === "data-slot" ? "slot" in node.dataset : node.type === match[3]));
    }));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
}
const root = new Element("section"), ids = {};
for (const [id, tag] of Object.entries({
  "scene-select":"select", "scene-name":"input", "scene-kind":"select", "scene-tempo":"input", "scene-bri":"input",
  "scene-transition":"input", "scene-plays":"select", "scene-direction":"select", "scene-stops":"div", "scene-add":"button",
  "scene-save":"button", "scene-reset":"button", "scene-hide":"button", "scene-delete":"button", "favourites-form":"form",
  "favourite-fields":"div", "library-reload":"button", "library-message":"p", "scene-form":"form"
})) { ids[id] = new Element(tag); root.append(ids[id]); }
const submit = new Element("button"); submit.type = "submit"; ids["favourites-form"].append(submit);
global.document = {
  createElement: tag => new Element(tag),
  querySelectorAll: selector => selector === ".stop" ? root.all().filter(e => e.className?.split(" ").includes("stop"))
    : root.querySelectorAll(selector.replace(/\.library /g, ""))
};
const $ = id => ids[id], say = (id, value) => { $(id).textContent = value; };
const GROUP={season:1,mood:1,nature:1,colour:1,mine:1}, REASON={user:1,timer:1,foreign:1,shutdown:1};
let status = fixture.base, libraryBusy=false, libraryUncertain=false, libraryNotice="";
let libraryRevision=-1, editorRevision=-1, favouriteRevision=-1, editorId="new";
let seq=0, op=0, page="0123456789abcdef", settled=0, seenAt=0, seenWall=0, anchor=0, seenClock=0, fault="", missed=0, again=0;
const dirty=new Map(), LIMIT_MS=1000, clientId=()=>page, isLive=()=>true, poll=()=>{};
const render = () => T.renderLibrary();
let T;
eval(code + "\nT={renderLibrary,openScene,readScene,colourEditor,validSceneDraft};");

let index=0, overtake=null;
global.fetch = async (path, options) => {
  const expected = fixture.steps[index++];
  assert.ok(expected, "unexpected request");
  assert.equal(path, expected.path);
  assert.deepEqual(JSON.parse(options.body), expected.body);
  if (overtake) { status = overtake; settled = ++seq; overtake = null; }
  return {ok:true, text:async()=>JSON.stringify(expected.reply)};
};
const event = {preventDefault(){}};
const name = () => $("favourite-fields").children[0].children[1].children[0];
const choose = slot => $("favourite-fields").querySelectorAll("button[data-slot]")[slot-1].onclick();
const enabled = () => { assert.equal($("scene-save").disabled,false); assert.equal(submit.disabled,false); };
const locked = () => { assert.equal($("scene-save").disabled,true); assert.equal(submit.disabled,true); };

(async () => {
  T.renderLibrary(); enabled();
  name().value = "Lesen"; $("scene-name").value = "Entwurf";
  // A later-started poll can show the old revision while the write is pending.
  // The confirmed response must still advance both drafts, even when the
  // request-sequence guard retains that poll's playback snapshot temporarily.
  overtake={...fixture.base,library_pending:true};
  await choose(2);
  assert.equal(editorRevision,fixture.steps[0].reply.library_revision);
  assert.equal(favouriteRevision,fixture.steps[0].reply.library_revision);
  status=fixture.steps[0].reply; T.renderLibrary(); enabled();
  assert.equal(name().value,"Lesen"); assert.equal($("scene-name").value,"Entwurf");
  await $("favourites-form").onsubmit(event); enabled();
  name().value = "Abend";
  await $("scene-form").onsubmit(event); enabled();
  const own = editorId;
  assert.match(own,/^mine-[0-9a-f]{16}$/); assert.equal(name().value,"Abend");
  $("scene-name").value = "Entwurf zwei";
  await $("scene-form").onsubmit(event); enabled(); assert.equal(name().value,"Abend");
  await $("favourites-form").onsubmit(event); enabled();
  assert.equal($("scene-name").value,"Entwurf zwei");
  T.openScene("rainbow"); $("scene-name").value="Regen"; name().value="Ungespeichert";
  await $("scene-form").onsubmit(event); enabled();
  await $("scene-reset").onclick(); enabled(); assert.equal($("scene-name").value,"Regenbogen");
  await $("scene-hide").onclick(); enabled(); assert.equal($("scene-hide").textContent,"Wieder anzeigen");
  await $("scene-hide").onclick(); enabled(); assert.equal($("scene-hide").textContent,"Ausblenden");
  T.openScene(own); await $("scene-delete").onclick(); enabled(); assert.equal(editorId,"new");
  assert.equal(name().value,"Ungespeichert");

  // Foreign revisions keep both drafts locked, even after another own choice.
  $("scene-name").value="Lokal"; status=fixture.foreign; T.renderLibrary(); locked();
  await choose(4); locked();
  assert.equal(name().value,"Ungespeichert"); assert.equal($("scene-name").value,"Lokal");
  $("library-reload").onclick(); enabled(); assert.equal(name().value,"Abend");

  // A poll newer than the confirmed reply must not be mistaken for our write.
  name().value="Behalten"; $("scene-name").value="Auch behalten";
  overtake=fixture.overtaken;
  await choose(5); locked();
  assert.equal(name().value,"Behalten"); assert.equal($("scene-name").value,"Auch behalten");

  // Display the exact reciprocal in Kelvin; preserve every supported wire CT.
  for (let ct=153;ct<=500;ct++) {
    const box=T.colourEditor({ct}), input=box.children[1].children[0];
    assert.match(box.children[1].textContent,/Kelvin/);
    assert.equal(Number(input.value),1000000/ct);
    assert.deepEqual(box.readColour(),{ct});
    input.value=2500; assert.deepEqual(box.readColour(),{ct:400});
    input.value=6500; assert.deepEqual(box.readColour(),{ct:154});
  }
  const still={name:"Test",kind:"still",colours:[{ct:270},{ct:370}],tempo:null,bri:80,transition:0,plays:"loop",direction:"forward"};
  assert.equal(T.validSceneDraft(still),true);
  assert.equal(T.validSceneDraft({...still,colours:[{ct:270,position:0},{ct:370}]}),false);
  assert.equal(index,fixture.steps.length);
  console.log(JSON.stringify({requests:index,ct_roundtrips:348}));
})().catch(error => { console.error(error); process.exitCode=1; });
