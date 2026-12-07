// Drive the real page under a minimal DOM. Replies are produced by the real
// controller in test_farbspiel.py, and every emitted request is compared to it.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const fixture = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(process.argv[2], "utf8");
const code = source.slice(source.indexOf("        function validStatus("), source.indexOf("        function check(name, value)"));
const presentation = source.slice(source.indexOf("        const LOOK ="), source.indexOf("        const ROUND_MIN"))
  + source.slice(source.indexOf("        function options("), source.indexOf('        options($("offs")'))
  + source.slice(source.indexOf('        options($("endl")'), source.indexOf('        options($("plays")'));
const endStart = source.indexOf('            say(\n              "st2",\n              status.ends_at');
const endStatus = source.slice(endStart, source.indexOf('          } else {', endStart));

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.parent = null;
    this.dataset = {}; this.value = ""; this.type = ""; this.attrs = {};
    this.disabled = false; this.hidden = false;
  }
  set textContent(value) { this.text = String(value); this.replaceChildren(); }
  get textContent() { return (this.text || "") + this.children.map(c => c.textContent).join(""); }
  set value(value) { this.inputValue = String(value); }
  get value() { return this.inputValue; }
  get valueAsNumber() { return this.value === "" ? NaN : Number(this.value); }
  append(...nodes) {
    for (let node of nodes) {
      if (typeof node === "string") { const text = new Element("#text"); text.textContent = node; node = text; }
      node.remove(); node.parent = this; this.children.push(node);
    }
  }
  addEventListener(type, handler) { this["on"+type] = handler; }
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
  "favourite-fields":"div", "library-reload":"button", "library-message":"p", "scene-form":"form", "endl":"div", "st2":"p"
})) { ids[id] = new Element(tag); root.append(ids[id]); }
const submit = new Element("button"); submit.type = "submit"; ids["favourites-form"].append(submit);
global.document = {
  createElement: tag => new Element(tag),
  querySelectorAll: selector => selector === ".stop" ? root.all().filter(e => e.className?.split(" ").includes("stop"))
    : root.querySelectorAll(selector.replace(/\.library /g, ""))
};
const $ = id => ids[id], say = (id, value) => { $(id).textContent = value; };
const clock = epoch => String(epoch);
const GROUP={season:1,mood:1,nature:1,colour:1,mine:1}, REASON={user:1,timer:1,foreign:1,shutdown:1};
let status = fixture.base, libraryBusy=false, libraryUncertain=false, libraryNotice="";
let libraryRevision=-1, editorRevision=-1, favouriteRevision=-1, editorId="new";
let seq=0, op=0, page="0123456789abcdef", settled=0, seenAt=0, seenWall=0, anchor=0, seenClock=0, fault="", missed=0, again=0, v3=false;
const dirty=new Map(), LIMIT_MS=1000, clientId=()=>page, isLive=()=>true, poll=()=>{};
const render = () => T.renderLibrary();
let T;
eval(presentation + code + "\nT={renderLibrary,openScene,readScene,colourEditor,validSceneDraft,renderEnd(){" + endStatus + "}};");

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
const lockMessage = "Der Stand wurde geändert. Entwürfe prüfen oder Stand übernehmen.";
const editScene = () => {
  $("scene-name").value="Ungespeicherte Szene"; $("scene-tempo").value=75; $("scene-bri").value=42;
  $("scene-transition").value=20; $("scene-plays").value="pingpong"; $("scene-direction").value="reverse";
  const stop = $("scene-stops").children[0];
  stop.children[0].children[0].value="ct"; stop.children[1].children[0].value=2500;
  stop.children[4].children[0].value=.01;
  return T.readScene();
};

(async () => {
  // Independent regressions can also run against the pre-fix page, without
  // unrelated copy or Kelvin assertions masking the behaviour under test.
  const regression = process.argv[3];
  if (regression === "foreign-lock") {
    T.renderLibrary(); enabled();
    await choose(2); enabled();
    assert.equal($("library-message").textContent,"Gespeichert.");
    name().value="Ungespeichert"; $("scene-name").value="Lokal";
    status=fixture.foreign; T.renderLibrary(); locked();
    assert.equal($("library-message").textContent,lockMessage,"foreign lock replaces saved notice");
    T.renderLibrary(); locked();
    assert.equal($("library-message").textContent,lockMessage);
    assert.equal(name().value,"Ungespeichert"); assert.equal($("scene-name").value,"Lokal");
    assert.equal(index,1);
    console.log(JSON.stringify({regression,requests:index})); return;
  }
  if (regression === "visibility-draft") {
    status=fixture.steps[6].reply; index=7;
    T.renderLibrary(); T.openScene("rainbow");
    name().value="Ungespeichert";
    const unsavedScene=editScene(), stops=$("scene-stops").children.slice();
    for (const label of ["Wieder anzeigen","Ausblenden"]) {
      await $("scene-hide").onclick(); enabled();
      assert.equal($("scene-hide").textContent,label);
      assert.deepEqual(T.readScene(),unsavedScene,"hide/restore preserves the whole scene draft");
      stops.forEach((stop,i) => assert.equal($("scene-stops").children[i],stop));
      assert.equal(name().value,"Ungespeichert");
      assert.equal(editorRevision,status.library_revision); assert.equal(favouriteRevision,status.library_revision);
    }
    assert.equal(index,9);
    console.log(JSON.stringify({regression,requests:index-7})); return;
  }
  assert.equal(regression,undefined);
  T.renderLibrary(); enabled();
  const whiteFavourites = [...$("favourite-fields").children].slice(0,5).map(row => [
    row.children[1].children[0].value, row.children[2].children[1].children[0].value
  ]);
  assert.deepEqual(whiteFavourites, [["Daylight","6061"],["Cool","4545"],["Neutral","3704"],["Warm","2703"],["Candle","2198"]]);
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
  const unsavedScene = editScene();
  assert.equal(unsavedScene.colours[0].ct,400); assert.equal(unsavedScene.colours[0].position,.01);
  await $("scene-hide").onclick(); enabled(); assert.equal($("scene-hide").textContent,"Wieder anzeigen");
  assert.deepEqual(T.readScene(),unsavedScene); assert.equal(editorRevision,status.library_revision);
  await $("scene-hide").onclick(); enabled(); assert.equal($("scene-hide").textContent,"Ausblenden");
  assert.deepEqual(T.readScene(),unsavedScene); assert.equal(editorRevision,status.library_revision);
  T.openScene(own); await $("scene-delete").onclick(); enabled(); assert.equal(editorId,"new");
  assert.equal(name().value,"Ungespeichert");

  // Foreign revisions keep both drafts locked, even after another own choice.
  assert.equal($("library-message").textContent,"Gespeichert.");
  $("scene-name").value="Lokal"; status=fixture.foreign; T.renderLibrary(); locked();
  assert.equal($("library-message").textContent,lockMessage);
  T.renderLibrary(); assert.equal($("library-message").textContent,lockMessage);
  await choose(4); locked();
  assert.equal($("library-message").textContent,lockMessage);
  assert.equal(name().value,"Ungespeichert"); assert.equal($("scene-name").value,"Lokal");
  $("library-reload").onclick(); enabled(); assert.equal(name().value,"Abend");

  // A poll newer than the confirmed reply must not be mistaken for our write.
  name().value="Behalten"; $("scene-name").value="Auch behalten";
  overtake=fixture.overtaken;
  await choose(5); locked();
  assert.equal($("library-message").textContent,lockMessage);
  assert.equal(name().value,"Behalten"); assert.equal($("scene-name").value,"Auch behalten");

  // Whole-Kelvin fields preserve every supported wire CT, including 153 mired.
  for (let ct=153;ct<=500;ct++) {
    const box=T.colourEditor({ct}), input=box.children[1].children[0];
    assert.match(box.children[1].textContent,/Kelvin/);
    assert.equal(input.value,String(Math.round(1000000/ct)));
    assert.equal(Number(input.min),2000); assert.equal(Number(input.max),6536); assert.equal(input.step,"1");
    assert.ok(input.valueAsNumber>=Number(input.min) && input.valueAsNumber<=Number(input.max));
    assert.deepEqual(box.readColour(),{ct});
    input.value=2500; assert.deepEqual(box.readColour(),{ct:400});
    input.value=6500; assert.deepEqual(box.readColour(),{ct:154});
  }
  const still={name:"Test",kind:"still",colours:[{ct:270},{ct:370}],tempo:null,bri:80,transition:0,plays:"loop",direction:"forward"};
  assert.equal(T.validSceneDraft(still),true);
  assert.equal(T.validSceneDraft({...still,colours:[{ct:270,position:0},{ct:370}]}),false);
  // Run the real end-look options and running-status copy with the page driver.
  assert.equal($("endl").children[0].children[1].textContent,"Lieblingsfarben");
  status={...fixture.base,ends_at:123,settings:{...fixture.base.settings,end:"default"}};
  T.renderEnd(); assert.equal($("st2").textContent,"Endet um 123 mit Lieblingsfarben");
  status.settings.end="off";
  T.renderEnd(); assert.equal($("st2").textContent,"Endet um 123 mit Aus");
  status.ends_at=null; status.started_at=100;
  T.renderEnd(); assert.equal($("st2").textContent,"Seit 100, ohne Ende");
  assert.equal(index,fixture.steps.length);
  console.log(JSON.stringify({requests:index,ct_roundtrips:348}));
})().catch(error => { console.error(error); process.exitCode=1; });
