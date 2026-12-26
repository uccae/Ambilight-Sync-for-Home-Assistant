import assert from "node:assert/strict";
import { test } from "node:test";

globalThis.HTMLElement = class {};
globalThis.document = { hidden: false };
let Panel;
globalThis.customElements = { get: () => undefined, define: (_, element) => { Panel = element; } };
await import("../custom_components/ambilight_sync/frontend/panel.js");

test("HA menu receives viewport and hass updates without discarding panel edits", () => {
  const menu = {};
  const connection = {};
  const original = { connection, themes: { darkMode: false } };
  const updated = { connection, themes: { darkMode: true } };
  const draft = { unsaved: true };
  const panel = Object.create(Panel.prototype);
  Object.assign(panel, {
    _hass: original, _draft: draft, _dirty: true, dataset: {},
    shadowRoot: { getElementById: () => menu },
  });
  panel.narrow = true;
  assert.equal(menu.hass, original);
  assert.equal(menu.narrow, true);
  panel.hass = updated;
  assert.equal(menu.hass, updated);
  panel.narrow = false;
  assert.equal(menu.narrow, false);
  assert.equal(panel._draft, draft);
  assert.equal(panel._dirty, true);
  let rerendered = false;
  panel._renderBase = () => { rerendered = true; menu.hass = null; };
  panel._render();
  assert.equal(rerendered, true);
  assert.equal(menu.hass, updated);
});

test("HA navigation remains available during loading and after a load error", () => {
  const menu = {};
  const panel = Object.create(Panel.prototype);
  Object.assign(panel, {
    _hass: { language: "en" }, _narrow: true,
    shadowRoot: { innerHTML: "", getElementById: () => menu },
  });
  for (const render of [() => panel._renderLoading(), () => panel._renderError("<failure>")]) {
    render();
    assert.match(panel.shadowRoot.innerHTML, /<ha-menu-button id="ha-menu"/);
    assert.equal(menu.hass, panel.hass);
    assert.equal(menu.narrow, true);
  }
  assert.match(panel.shadowRoot.innerHTML, /&lt;failure&gt;/);
});

function colorTestPanel(sendMessagePromise) {
  const nodes = {
    "debug-test-status": { isConnected: true, textContent: "" },
    "debug-test-result": { hidden: true, textContent: "" },
    "debug-light": { value: "light.test" },
    "debug-pattern": { value: "blue" },
  };
  const panel = Object.create(Panel.prototype);
  Object.assign(panel, {
    _entryId: "tv", _entryEpoch: 0, _editPresetId: "a",
    _hass: { language: "en", connection: { sendMessagePromise } },
    _draft: { profile_config: { presets: { a: { rendering: { mode: "ambient" } } } } },
    shadowRoot: { getElementById: id => nodes[id] },
    _readCurrentPresetControls: () => {},
  });
  return { panel, nodes };
}

test("stopping Debug ignores an outstanding preview response", async () => {
  let resolve;
  const { panel, nodes } = colorTestPanel(() => new Promise(done => { resolve = done; }));
  const pending = panel._runColorTest("preview");
  panel._stopColorTest();
  resolve({ test: { output_rgb: [0, 0, 255] } });
  await pending;
  assert.equal(nodes["debug-test-result"].hidden, true);
});

test("an older failed Debug request cannot overwrite a newer result", async () => {
  let reject;
  let calls = 0;
  const { panel, nodes } = colorTestPanel(() => ++calls === 1
    ? new Promise((_, fail) => { reject = fail; })
    : Promise.resolve({ test: { output_rgb: [0, 255, 0] } }));
  const old = panel._runColorTest("preview");
  await panel._runColorTest("preview");
  reject(new Error("Old request failed"));
  await old;
  assert.equal(nodes["debug-test-status"].textContent, "");
  assert.match(nodes["debug-test-result"].textContent, /\[0,255,0\]/);
});

test("status polling leaves TV frames to the dedicated preview request", async t => {
  t.after(() => { document.hidden = false; });
  const panel = Object.create(Panel.prototype);
  const oldFrame = { top: [[10, 0, 0]] };
  const newFrame = { top: [[20, 0, 0]] };
  const requests = [];
  Object.assign(panel, {
    _entryId: "tv",
    _tab: "atmosphere",
    _tvPreview: oldFrame,
    isConnected: true,
    getClientRects: () => [1],
    _hass: {
      connection: {
        sendMessagePromise: async (message) => {
          requests.push(message);
          if (message.type.endsWith("/get_status")) {
            return { running: true, previews: {}, diagnostics: {}, tv_preview: null };
          }
          return { tv_preview: newFrame };
        },
      },
    },
    _updateAmbientPreview: () => {},
    _updateStatusDom: () => {},
    _updatePreviewDom: () => {},
    _updateDiagnosticsDom: () => {},
  });
  await panel._refreshStatus();
  assert.equal(panel._tvPreview, oldFrame);
  assert.deepEqual(requests[0], {
    type: "ambilight_sync/get_status", entry_id: "tv", include_tv_preview: false,
  });
  await panel._refreshTVPreview();
  assert.equal(panel._tvPreview, newFrame);
  assert.deepEqual(requests[1], { type: "ambilight_sync/get_tv_preview", entry_id: "tv" });
  document.hidden = true;
  await panel._refreshTVPreview();
  assert.equal(requests.length, 2);
});

test("Ambient drafts keep per-preset options and overrides in either locale", () => {
  const panel = Object.create(Panel.prototype);
  const lamp = "light.test";
  const ambient = { global:{brightness_model:"peak"}, lights:{[lamp]:{overrides:{ambient_material:false}}},
    rendering:{mode:"ambient",behavior:"atmospheric",options:{ambient_diffusion:25,phosphor_enabled:false}} };
  const other = { global:{},lights:{},rendering:{mode:"ambient",behavior:"matte"} };
  Object.assign(panel,{
    _editPresetId:"test", _hass:{language:"ru"},
    _draft:{profile_config:{active_preset:"test",presets:{test:ambient,other}}},
  });
  assert.match(panel._roomMarkup(), /Распространение света/);
  assert.match(panel._lightCard(lamp), /data-override-check="ambient_material" checked/);
  assert.equal(panel._ambientValues().ambient_diffusion,25);
  assert.equal(panel._ambientValues().phosphor_enabled,false);
  panel._editPresetId="other";
  panel._hass.language="en";
  assert.match(panel._roomMarkup(), /Light propagation/);
  assert.equal(panel._ambientValues().ambient_diffusion,55);
  assert.equal(panel._ambientValues().phosphor_enabled,false);
  assert.deepEqual(ambient.rendering.options,{ambient_diffusion:25,phosphor_enabled:false});
});

test("Debug preview submits the draft without requesting lamp playback", async () => {
  const panel=Object.create(Panel.prototype);
  const nodes={"debug-test-status":{isConnected:true},"debug-test-result":{hidden:true},
    "debug-light":{value:"light.test"},"debug-pattern":{value:"blue"}};
  const requests=[];
  Object.assign(panel,{
    _entryId:"tv", _entryEpoch:0, _editPresetId:"a",
    _hass:{language:"en",connection:{sendMessagePromise:async message=>{
      requests.push(message);
      return {test:{output_rgb:[0,0,255],brightness:255}};
    }}},
    _draft:{profile_config:{presets:{a:{rendering:{mode:"ambient",options:{ambient_direct:true}}}}}},
    shadowRoot:{getElementById:id=>nodes[id]},
    _readCurrentPresetControls:()=>{},
  });
  await panel._runColorTest("preview");
  assert.equal(requests.length,1);
  assert.equal(requests[0].action,"preview");
  assert.equal(requests[0].preset.rendering.options.ambient_direct,true);
  assert.equal(nodes["debug-test-result"].hidden,false);
  assert.match(nodes["debug-test-result"].textContent,/\[0,0,255\]/);
});

test("external selection refreshes a clean panel and leaves a dirty draft intact", async () => {
  const updated={entry_id:"tv",profile_revision:"new",profile_config:{active_preset:"b",presets:{a:{},b:{}}}};
  const status={profile_revision:"new",active_preset:"b"};
  const connection={sendMessagePromise:async request=>request.type.endsWith("/get_status")?status:{entries:[updated]}};
  for(const dirty of [true,false]){
    const panel=Object.create(Panel.prototype);
    Object.assign(panel,{
      _hass:{connection},_entryId:"tv",_editPresetId:"a",isConnected:true,_dirty:dirty,
      _draft:{profile_revision:"old",profile_config:{active_preset:"a",presets:{a:{local:true},b:{}}}},
      _updateStatusDom:()=>{},_updatePreviewDom:()=>{},_updateDiagnosticsDom:()=>{},_render:()=>{},
    });
    await panel._refreshStatus();
    assert.equal(panel.profile.active_preset,dirty?"a":"b");
    assert.equal(panel._editPresetId,dirty?"a":"b");
    assert.equal(panel._draft.profile_revision,dirty?"old":"new");
    assert.equal(panel._conflict,dirty);
    if(dirty)assert.equal(panel.currentPreset.local,true);
  }
});

test("participation responses keep the room revision paired with the local geometry", async () => {
  const panel = Object.create(Panel.prototype);
  let onChange;
  const input = {
    checked: true,
    dataset: { participating: "light.test" },
    addEventListener: (_, listener) => { onChange = listener; },
  };
  Object.assign(panel, {
    _entryId: "tv",
    _entryEpoch: 1,
    _dirty: true,
    _draft: { room_revision: "old", room: { tv: { x: 1 } } },
    _hass: { connection: { sendMessagePromise: async () => ({ room_revision: "new" }) } },
    shadowRoot: {
      querySelectorAll: selector => selector === "[data-participating]" ? [input] : [],
      getElementById: () => null,
    },
    _updateStatusDom: () => {},
  });
  panel._wireRefinement();
  await onChange();
  assert.equal(panel._lastStatus.room_revision, "new");
  assert.equal(panel._draft.room_revision, "old");
  assert.equal(panel._draft.room.tv.x, 1);
});

test("cancelled TV switch preserves unsaved fields and room edits", t => {
  const panel = Object.create(Panel.prototype);
  const draft = { entry_id: "a", room: { tv: { x: 2 } } };
  const select = { value: "b" };
  Object.assign(panel, {
    _entryId: "a", _draft: draft, _dirty: true, _editPresetId: "night",
    _roomHistory: [{}], _hass: { language: "ru" },
  });
  const previous = globalThis.window;
  t.after(() => { globalThis.window = previous; });
  globalThis.window = { confirm: () => false };
  panel._switchEntry(select);
  assert.equal(select.value, "a");
  assert.equal(panel._entryId, "a");
  assert.equal(panel._draft, draft);
  assert.equal(panel._editPresetId, "night");
  assert.equal(panel._roomHistory.length, 1);
  assert.equal(panel._dirty, true);
});

test("a new room revision invalidates undo, redo and in-progress edits", async () => {
  const panel = Object.create(Panel.prototype);
  const entry = {
    entry_id: "tv", room_revision: "new", room: { tv: { x: 5 } },
    profile_config: { active_preset: "a", presets: { a: {} } },
  };
  const connection = { sendMessagePromise: async () => ({ entries: [entry] }) };
  Object.assign(panel, {
    _entryId: "tv", _editPresetId: "a", isConnected: true, _hass: { connection },
    _draft: { ...entry, room_revision: "old" },
    _roomHistory: [{}], _roomFuture: [{}], _roomInputBefore: {}, _roomDrag: {},
    _render: () => {},
  });
  await panel._refreshEntryConfig({ entryId: "tv", connection });
  assert.deepEqual(panel._roomHistory, []);
  assert.deepEqual(panel._roomFuture, []);
  assert.equal(panel._roomInputBefore, null);
  assert.equal(panel._roomDrag, null);
  panel._roomUndo();
  panel._roomUndo(true);
  assert.equal(panel._draft.room.tv.x, 5);
});

test("manual light stays selectable without renewing the identify lease", async () => {
  const panel = Object.create(Panel.prototype);
  let message;
  Object.assign(panel, {
    _entryId: "tv", _roomNode: "light.test", _tab: "atmosphere",
    _editPresetId: "a", isConnected: true, _identifySeq: 0, _identifySerial: Promise.resolve(),
    _draft: { profile_config: { presets: { a: { rendering: { mode: "ambient" } } } } },
    _hass: { language: "ru", connection: { sendMessagePromise: async () => ({ manual: true }) } },
    _setIdentifyMessage: value => { message = value; },
  });
  panel._identifyRoomNode();
  await panel._identifySerial;
  assert.match(message, /ручным управлением/);
  assert.equal(panel._roomNode, "light.test");
  assert.equal(panel._identifyLeaseTimer, null);
});
