# lightycon — contract v3, OPS-867 draft r4

This proposed public service/reader contract retains the 27 r3 reader-review items and applies the binding r3 confirm-review. It specifies behavior and acceptance gates; it is not implementation, pairing, hardware, release or deployment evidence. Product code belongs in lightycon; deployment configuration belongs to its operator. Schema discriminators are independent of software release versions. No release-version migration is authorized here.

## 1. Baseline, scalars, bounds and rollout

The sole inherited baseline is the **agreed Farbspiel contract v2 r4**, including its one-number-rule amendment. Its unified engine, recipes, colour profile, root CRUD, six favourites, default looks, pendant scheduler, request boundary, operation ordering and durable-library semantics remain authoritative except for the explicit v3 changes below. The earlier factory-position precision qualification is withdrawn: all factory stop positions are rounded to the nearest four-place decimal, ties to even. Thus thirds/sixths use 0.3333, 0.1667, 0.6667 and 0.8333; the maximum displacement is 0.00005 of a round. Record that intentional change in the implementation diff and recaptured producer goldens. No copying exception, alternate engine or implicit precision repair remains.

**Version separation.** V2 remains its exact frozen shape: one pendant, and every entry's targets exactly pendant/self. V3 alone introduces these adapters, summaries, target detail/mapping routes, layouts, effects and house actions. V3 catalogue entries omit targets entirely (§5). Ordinary SceneInput remains exactly the inherited eight keys and never carries targets. Every versioned v3 status/write envelope has integer contract_version=3. Reject the whole object for unknown keys, null/string/bool/float/wrong-version tags or a shape from another branch. An absent status discriminator selects exact v1.1 validation only. The only unversioned write exceptions are in §6; there is no extension negotiation, capabilities endpoint, version query or subset projection. A v3 producer answers status with v3 even to an old reader, which must refuse it.

All JSON is UTF-8. Reject duplicate keys recursively, unpaired surrogates, nonfinite numbers and unknown object keys. Integers exclude booleans and floating-point representations. Object-key order has no meaning; specified array order does. Bounds written a..b include both endpoints; a<=x<b excludes the right endpoint. Byte bounds count decoded UTF-8 before JSON escaping; response/request bounds count encoded UTF-8 including escaping. Emit compact JSON with no optional whitespace or unnecessary ASCII escaping. Catalogue/recipe and geometry numbers are plain decimals with at most four fractional digits, never exponent notation; factory data follows the same rule as authored data. Do not silently clamp, sort, merge duplicate stops or repair input. Internal curve evaluation stays unrounded. Geometry serialization uses nearest-even four-place rounding, normalizes -0 to 0, and rejects a transform that cannot retain its declared valid bounds. Inherited pendant wire/sent colours keep v2's explicit one-decimal hue and six-decimal mixed-saturation rounding; those are output samples, not catalogue or geometry precision exceptions. Non-pendant frame samples have the rounding in §3.

| Scalar | Closed definition |
| --- | --- |
| Name | 1..32 Unicode scalars; LightName 1..64; FriendlyName 1..128; ElementName 1..32. |
| Text restrictions | For all names/opaque display strings: no U+0000–001F, U+007F–009F, U+2028/2029, U+061C, U+200E/200F, U+202A–202E or U+2066–2069; not entirely Unicode White_Space. No trimming or translation. |
| LightId, SceneId | ASCII `^[a-z0-9-]{1,24}$`. OwnId is exactly `^mine-[0-9a-f]{16}$`; BuiltinId is a known factory ID. |
| OpaqueId | 1..128 Unicode scalars under the text restrictions; nonsecret. House RunId is narrower: exactly 32 lowercase hex digits. |
| ResourceId | Nonsecret adapter-local ASCII index, integer 0..65535; public geometry never uses vendor UUIDs. |
| LowercaseSHA256 | Exactly 64 ASCII lowercase hex digits; opaque to readers. |
| Revision | Integer 0..9007199254740991, no wrap/reuse. |
| Time | Finite nonnegative Unix seconds, 0..253402300799.9999; plain decimal with at most four fractional digits. Round output nearest-even; animation uses a separate monotonic clock. |
| Phase | Finite 0<=p<1; emit floor(p*10000)/10000 so rounding cannot yield 1. The curve uses the internal unrounded phase. |
| PositiveSeconds | Finite 0<s<=3600, at most four fractional digits. Pendant interval, when non-null, is 1..3600. |
| Number | Geometry coordinate in -65535..65535 unless narrowed; at most four fractional digits. PositiveNumber is 0.0001..65535. |
| EffectId | 1..128 UTF-8 bytes under the text restrictions and the closed prefixes in §4. |
| EffectName | 1..96 UTF-8 bytes under the text restrictions. |
| EffectRef | Exactly {id:EffectId,name:EffectName}; at most 467 encoded bytes, including both keys, punctuation and worst-case escaping. Writes accept only EffectId, never EffectRef. |
| Slot | Exactly one of the strings "1".."6". |

Colour is exactly {hue:0..720,sat:0..100} or {ct:integer153..500}, CT in mired. A moving Stop adds required position:0..1; a still Colour/favourite/sent sample has no position. Moving recipes have 2..8 strictly increasing Stops, tempo integer2..3600, bri integer1..100, transition integer0..100, plays loop/pingpong, direction forward/reverse. A recipe's own loop requires last.position-first.position<1; pingpong may use 0 and 1. Settings.plays=loop on an endpoint-0/1 recipe is accepted, with a hard wrap cut and no division by zero. Still recipes have exactly two Colours, tempo=null, transition=0, plays=loop, direction=forward, otherwise 400 bad-request. Settings retain integer round2..3600, brightness1..100, offset0..359, duration0..1440 minutes, end default/off. Favourite is exactly {id:Slot,name:Name,colour:Colour}; six entries in slot order, plus chosen:Slot.

**Unconditional response ceiling: 131072 bytes (128 KiB).** It applies to every status, detail, successful write/create wrapper, HouseStatus/HouseAction and error. The catalogue union is at most 63 entries: 31 factory entries plus 0..32 own scenes, counted once across visible and hidden. That factory count is a producer invariant, not a reader hardcoded-ID/count requirement. Status contains no target payloads, geometry arrays, effect lists/current arrays or frame samples. Those have separate bounded routes. A configured light has the cardinality in §2. Snapshot size has its independent bound in §5.

Before activating configuration or committing a library transaction, reserve the maximum **escaped** encoded status/create/house wrappers over every mutable field's type range, including non-null running/effect sent data, all per-light favourites, aliases, names, timestamps, revisions, enums and library_pending. Do not measure only the current idle/null state. Also reserve each affected targets response and request representation, including retained orphans, plus layout/effects/frame detail sizes independently. Oversize candidates are refused **before staging** with 400 {"error":"size-limit"}, not bad-request. Configuration that cannot fit fails activation; no partial inventory. Oversize observed detail is unavailable/size-limit with null/empty payload as specified, cannot enable that output capability, and is never truncated. Actual serialization checks remain mandatory after reservation. A smaller status cap is not inferred from the size of this document. The handoff report supplies a computed conservative maximum for 16 lights at the status types' maxima.

**V3 two-release rollout gate.** Before switching the v3 producer, TWO consecutive hausnetz releases must carry and pass the exact v2/v3 reader, retaining v1.1 as long as a supported/rollback producer needs it, because automatic rollback selects the preceding release. Pin independent full-version fakes, record their QA and the readiness text on both owning tickets, and obtain HNET-PLAN's explicit signal. Neither the active nor automatic previous release may lack the required reader. The v2 rollout gate is recorded separately on the v2 tickets as an amendment to v2 and in lightycon's docs/contract-v2.md; this v3 text does not amend v2, which stays as agreed. No partial producer may claim a complete version. Preserve all supported fake pins. Roll a producer back only with its exact compatible backed-up state while protecting newer state; never run v2 against v3 storage. This draft grants no push or deployment.

## 2. Identity, status, route truth and listed-only policy

At most 16 configured logical lights; pendant is required, first, and unique. Other lights sort by ASCII LightId. Hausnetz owns rooms and matches DeviceRefs live. DeviceRefs and light, element and effect names are live reader data: hausnetz must not store, log or export them. An unmatched device stays unmatched. No room field, address, entity binding or credential enters a press. **Add light has no write route.** It is a read-only hausnetz view of devices hausnetz found that lightycon does not drive. Adding a driven light requires private lightycon configuration through the operator's PR path, including physical ownership and allowlist review. There is no API enrollment, discovery write, inventory write or inferred binding.

```text
StatusV3 = {
 contract_version:3, library_revision:Revision, library_pending:boolean,
 running:boolean, started_at:Time|null, ends_at:Time|null, server_time:Time,
 last_end:LastEnd|null, settings:SettingsV2, now:PendantNow,
 lamps:{up:"online"|"offline"|"unknown",down:"online"|"offline"|"unknown"},
 mqtt:"connected"|"disconnected",
 programs:[CatalogueEntry,...], hidden_programs:[CatalogueEntry,...],
 favourites:[six Favourite objects], chosen:Slot, lights:[Light,...]
}
Light = {
 id:LightId, name:LightName, kind:"pendant"|"hue-area"|"effects"|"wled",
 adapter:"pendant"|"hue"|"nanoleaf"|"lametric-sky"|"wled",
 mode:"direct"|"home-assistant", devices:[DeviceRef,...],
 paired:boolean, reachable:boolean,
 state:"listed-only"|"ready"|"offline"|"syncing"|"unpaired"|"needs-secret"|"unsupported",
 house_enabled:boolean, connection:Connection, capabilities:Capabilities,
 layout:LayoutSummary, effects:EffectsSummary,
 playback:PendantPlayback|OtherPlayback
}
Connection = {
 active:"direct"|"home-assistant"|null, fallback:boolean,
 reason:"configured"|"direct-unavailable"|null, checked_at:Time|null,
 direct_paired:boolean, ha_bound:boolean, ha_available:boolean,
 blocked:null|"listed-only"|"syncing"|"sync-unknown"|"not-paired"|"needs-secret"
             |"device-unreachable"|"unsupported"|"ambiguous-command"|"ha-unbound"
}
Capabilities = {
 on_off:boolean, colour:boolean, effects:boolean, spatial:boolean, brightness:boolean,
 pairing:"link-button"|"power-button"|"owner-secret"|"none",
 transport:null|"mqtt"|"hue-entertainment-v2"|"nanoleaf-http"|"lmsp"|"wled-json"|"ha-rest"
}
LayoutSummary = {
 status:"ready"|"stale"|"unavailable"|"unsupported",
 observed_at:Time|null, revision:LowercaseSHA256|null,
 reason:null|"not-paired"|"device-unreachable"|"home-assistant"|"not-supported"
            |"invalid-layout"|"size-limit"|"listed-only"|"orientation-unconfirmed"
}
EffectsSummary = {
 status:"ready"|"stale"|"unavailable"|"unsupported", observed_at:Time|null,
 revision:LowercaseSHA256|null, count:integer0..512,
 reason:null|"not-paired"|"device-unreachable"|"not-supported"|"unknown-current"
            |"size-limit"|"listed-only"
}
```

SettingsV2 is the historical type name, not a version tag: exactly light,program,round,brightness,offset,duration,end,transition,plays,direction. **settings.light equals its enclosing light's id**. program belongs to the visible/hidden catalogue; a hidden selection implies running=false, including independent effects. LastEnd is exactly {at:Time,reason:user|timer|foreign|shutdown,look:default|off|none}. PendantNow is exactly {phase:Phase,interval:number1..3600|null,sent:PendantSent|null}; interval has at most four fractional digits. PendantSent has exactly up,down,program,round,brightness,offset,transition,plays,direction with captured batch settings and actual normalized wire colours. PendantPlayback is exactly running,started_at,ends_at,last_end,settings,now,lamps,mqtt,favourites,chosen. **kind==pendant selects PendantPlayback; every other kind selects OtherPlayback.** No discriminator inference from available fields. All pendant top-level aliases equal lights[0].playback, taken from one locked snapshot; readers refuse mismatches. server_time, revisions and catalogues are global only.

```text
OtherPlayback = {
 running:boolean, playing:"scene"|"effect"|null,
 started_at:Time|null, ends_at:Time|null, last_end:LastEnd|null,
 settings:SettingsV2,
 now:{phase:Phase,interval:PositiveSeconds|null,sent:OtherSent|null},
 favourites:[six Favourite objects], chosen:Slot
}
OtherSent = {
 frame:LowercaseSHA256, at:Time, route:"direct"|"home-assistant",
 program:SceneId|null, effect:EffectRef|null, brightness:integer1..100,
 round:integer2..3600, offset:integer0..359, transition:integer0..100,
 plays:"loop"|"pingpong", direction:"forward"|"reverse",
 confirmation:"handoff"|"response"
}
```

playing=null iff stopped, scene for running selected root/mapped scenes (including an effect mapping), effect for an independent effect press. Independent effects preserve selected program/phase for later scene Start; sent.program=null, sent.effect non-null. A mapped native effect has its SceneId and non-null effect. Colour frames have effect=null. started_at is null iff stopped; ends_at is null iff stopped or duration=0, otherwise started_at+duration*60. Phase is sampled at server_time, freezes idle, and does not change still colours. Native effect/still interval=null. Clear sent/frame on start, stop/end/foreign loss and relevant delete/hide; partial batches never replace a complete snapshot.

**DeviceRefs and ownership.** A reference is exactly one lowercase canonical {ieee:0x plus16hex}, {mac:six colon-separated hex octets}, or pendant-only {z2m:FriendlyName}. No IP/entity/resource UUID is a DeviceRef. Known approved IEEE takes precedence for pendant, otherwise its approved runtime ref. Kind/adapter/cardinality is closed:

| kind / adapter | devices | Sharing |
| --- | --- | --- |
| pendant / pendant | Exactly two, upper then lower; each ieee/mac/z2m. | Physical destinations cannot occur in another light. |
| hue-area / hue | Exactly ONE mac: the bridge's MAC, never member MACs. | Bridge ref may repeat across areas only with disjoint explicit physical output membership. Buckets/credentials/guard ownership remain shared. |
| effects / nanoleaf | Exactly ONE mac for that controller. | No sharing. |
| effects / lametric-sky | Exactly ONE mac for that controller. | No sharing. |
| wled / wled | Exactly ONE mac for that controller. | No sharing; segment splitting into competing logical lights is outside this version. |

No duplicate refs within a light. Duplicate physical output ownership across MQTT, Hue membership, controllers and HA bindings is a configuration error disabling conflicting outputs, even if refs differ. A bridge-ref exception never permits overlapping area outputs. Real bindings live only in private runtime configuration; public fixtures use generic synthetic references. Readers receive neither HA entity IDs nor HA guard IDs, including inside errors/frames/layouts/effects; HA sample point IDs are entity:0..3.

**Route prerequisites and one state truth table.** paired refers to authorization on connection.active when non-null, otherwise the configured mode, never the reachability of an IP. Direct pendant requires validated MQTT authority; Hue/Nanoleaf/Sky require their own validated credential; configured WLED has no auth and is paired=true. HA requires validated HA authority plus the complete reviewed entity binding. Validation survives a transient outage, but a definitive unauthorized answer clears that route's validation. A valid fallback HA route can therefore give paired=true while direct credentials are invalid. connection.direct_paired independently reports authorization for the direct route under those same validation/revocation rules, regardless of selected mode, active/fallback route or reachability: false for missing/unvalidated direct authority, true for configured no-auth WLED. It grants no control or pairing permission through listed-only policy. A Hue area may therefore have paired=true in HA mode but direct_paired=false; the reader can explain that bridge pairing is needed for direct TV-sync observation instead of displaying unexplained sync-unknown. ha_bound means a complete private allowlisted binding exists; ha_available means its token, entity capabilities, recent health and guards are usable now. Neither exposes IDs. Reachability is successful health on that same selected/configured route within 30 s; false initially, on definite failure or expiry. checked_at is latest attempt, not a fabricated fresh readback.

Evaluate rows in order. P is that route's authorization boolean, R its health boolean, and '-' means either value; apply capability/guard eligibility as well as health.

| Condition | state | paired | reachable | connection.active / blocked |
| --- | --- | --- | --- | --- |
| Private listed-only policy set | listed-only | P | R | null / listed-only |
| Known external sync/realtime owner | syncing | P | R | selected route or null / syncing |
| Required sync guard unknown/stale | offline | P | R | selected route or null / sync-unknown |
| Ambiguous previous command quarantined | offline | P | R | selected route or null / ambiguous-command |
| Selected HA lacks complete binding | unsupported | false | false | null / ha-unbound |
| Required owner-provisioned authority absent/rejected | needs-secret | false | R | null / needs-secret |
| Button-created direct auth absent/rejected; no usable fallback | unpaired | false | R | null / not-paired |
| Required firmware/function not supported | unsupported | P | R | null / unsupported |
| Eligible authorized route with R=true, not closing | ready | true | true | chosen route / null |
| Otherwise, including closing | offline | P | false | last route or null / device-unreachable |

A direct fallback chooses eligible HA only before dispatch (§8); state/paired/capabilities then describe HA. active is null before selection or when no eligible route; reason is configured for the configured route, direct-unavailable for chosen fallback, otherwise null. Ready promises eligibility, not illumination or physical receipt. Own verified Hue streaming is not external sync. Listing and passive reads never turn on a lamp.

**Enforced listed-only state.** Private configuration ships the second panel controller and second strip controller listed-only; they remain visible even offline/unpaired. It masks house_enabled=false and output/pairing capabilities false, active=null, blocked=listed-only. Every addressed control route (settings, start, stop, favourites/chosen, connection, participation, layout write, pairing, effect) returns exactly 400 {"error":"listed-only"} before any downstream control, job or local playback change. House start/stop report skipped/listed-only for them with zero control, never accept them through an area/entity/shared route. Root recipe/mapping library edits may describe these lights but cannot operate them. Only a reviewed private configuration change by their owner lifts this policy; no API flag, enable checkbox, pair press or restore can lift it. Passive reads are allowed, and a cached validated layout may be shown. No tests drive, pair, flash, restore or change effects on these outputs. The owning session alone controls protected scripts/presets, with its backup process. WLED presets/configuration are never written on ANY device by lightycon, even for cleanup.

### Capability table

These are ceilings, reduced by validated firmware support, layout/effect validity, ownership and listed-only policy. Booleans describe supported route functions, not a promise that an offline route will work now; transport is null without a selected route. HA has no spatial capability or per-entity positions. Under A12, `brightness` is always present, is false for state `listed-only`, `unsupported` or `unpaired`, and can be true only when `connection.active` is non-null; every table ceiling is subject to these cross-field rules.

| Adapter / selected route | on_off | colour | effects | spatial | brightness (§11 A12) | pairing / transport |
| --- | --- | --- | --- | --- | --- | --- |
| pendant / direct | yes | yes | no | no (fixed pair) | yes | none / mqtt |
| hue / direct | yes | yes | no | yes with validated area/claim gate | yes when bound | link-button / hue-entertainment-v2 |
| nanoleaf / direct | yes | yes | catalogue-dependent | valid layout + firmware bulk gate | yes | power-button / nanoleaf-http |
| lametric-sky / direct (initial, §11 A8) | verified approximate off only | verified canvas only | no (`not-supported`) until a reviewed firmware fixture proves an effect surface | verified canvas only | verified canvas, pixel scaling | owner-secret / lmsp |
| wled / direct | yes | yes | catalogue-dependent | validated segments/map only | yes | none / wled-json |
| ANY adapter / home-assistant | explicit entities' intersection | supported colour intersection | effect-list intersection | no | bound entities' brightness intersection + brightness_pct service support | none / ha-rest |

Pendant accepts explicit HA mode/fallback and retains upper/lower semantics. Other lights use whole-device HA approximation. Sky initially selects its direct route with an owner-provided device key (§11 A8); a reviewed HA Sky light binding only makes HA eligible, and selecting it requires an explicit connection write.

## 3. Layouts, TV editor, geometry and frame samples

GET /api/lights/<id>/layout returns exactly {contract_version:3,light:LightId,layout:Layout}. Unknown light is 400 bad-request. Summary/detail revision races require refresh; never combine differing revisions.

```text
Layout = {
 status:"ready"|"stale"|"unavailable"|"unsupported", observed_at:Time|null,
 revision:LowercaseSHA256|null,
 reason:null|"not-paired"|"device-unreachable"|"home-assistant"|"not-supported"
            |"invalid-layout"|"size-limit"|"listed-only"|"orientation-unconfirmed",
 geometry:Geometry|null, path:Path|null
}
Path = {
 rule:"pendant-v2"|"tv-strip-v1"|"clockwise-v1"|"strip-v1",
 coordinate_space:"normalized-device"|"sky-pixel-canvas",
 aspect:PositiveNumber,
 points:[{id:PointId,x:0..1,y:0..1,position:0<=p<1,placed:"device"|"owner",
          device?:{x:0..1,y:0..1}},...]
}
```

**Axes, aspect, rotation.** All public x/y drawing coordinates are a front view, as the owner faces the installation: +x right, +y down; origin top left. Nanoleaf geometry centers use these screen axes before global rotation; path centers and drawn panel corners apply global rotation exactly once, with local orientation added for shape drawing. Path x/y normalize each non-collapsed axis of the **device emitting-geometry bounding box**, including panel sizes after global rotation, to [0,1]; a collapsed axis is 0.5. aspect is the physical width/height of that **same box**, not a separate point-center or owner-overlay box. The device box and aspect remain fixed for a given validated device layout; moving owner points never recomputes either or renormalizes x/y. Preserve aspect when drawing: x scales by aspect relative to y. For a collapsed axis use aspect=1 and retain the collapsed coordinate; a strip is drawn as a line. Nonrepresentable/zero non-degenerate aspect refuses invalid-layout rather than silent clamping. Hue front view projects native x/z, with screen x=native x and screen y=-native z; native y is depth, retained only in geometry. Never use native Hue x/y as the screen plane. Adapter transforms convert other native axes to this screen convention before publishing geometry.

Angles are degrees 0<=a<360, zero at the positive screen x direction; positive is clockwise in screen coordinates. Both global_orientation and panel orientation use that convention. A global rotation around bounding-box center uses x'=cx+dx*cos(a)-dy*sin(a), y'=cy+dx*sin(a)+dy*cos(a), then recomputes bounds. Panel orientation rotates its drawn shape around its own center, never its position again. The adapter converts manufacturer-specific zero/direction once. Per-panel side_length must be >0; a device-reported zero uses the **vendor nominal side length for that shape type** (side_source:"nominal"; see §11 A1); only a shape missing from the producer's nominal table draws as a **panel with side length 1 device layout unit** (side_source:"placeholder"), a known placeholder rather than a measured side length, retaining relative positions and recording the transform in the sanitized fixture. Negative/unknown sizes are invalid, not guessed. Four-place rounding applies to geometry, aspect and positions. Path position rounds nearest-even to four places modulo 1; readers use that published value verbatim, not recomputed angles/distances/ranks.

**PointId closed grammar and ordering.** ASCII, at most 16 bytes, no leading zero except 0. Allowed forms: up/down (pendant); channel:<n> with n0..255 (Hue local channel index); panel:<n> with n0..65535 (Nanoleaf stable numeric panel ID); pixel:<x>:<y> with x/y0..4095 (Sky); seg:<s>:<k> with s0..255 and k0..1799 (WLED segment local index and canonical emitting-sample ordinal); entity:<n> with n0..3 (HA binding ordinal). No other prefix/characters, entity IDs or vendor resource UUIDs. IDs are unique per light. Path points sort by ascending published position, then prefix ASCII and numeric components (up before down for pendant); entity samples use numeric entity order. Frame samples follow path order, or entity order for HA. Geometry arrays use local numeric element/channel/panel/segment order; Sky pixels are row-major. The producer pins private-to-local Hue index mapping for the configuration lifetime and treats membership/index reassignment as a layout change; it never exposes resource UUIDs.

Geometry is a closed union:

```text
PendantGeometry = {type:"pendant",points:["up","down"]}
HueGeometry = {
 type:"hue-area",
 elements:[{id:ResourceId,kind:"strip-segment"|"play-bar"|"bulb"|"spot"|"other",
            name:ElementName,path_role:"strip"|"bottom"|"outer",points:[PointId,...]},...],
 channels:[{id:integer0..255,element:ResourceId,x:Number,y:Number,z:Number,
            members:[{service:ResourceId,index:integer0..65535,light:ResourceId},...]},...],
 segments:[{service:ResourceId,index:integer0..65535,start:integer0..65535,length:integer1..65535},...],
 strip_order:[PointId,...]
}
NanoleafGeometry = {
 type:"nanoleaf",global_orientation:0<=a<360,
 panels:[{id:integer0..65535,x:Number,y:Number,orientation:0<=a<360,
          side_length:PositiveNumber,side_source:"device"|"nominal"|"placeholder",
          shape:"square"|"triangle"|"mini-triangle"|"hexagon"|"line"|"point"|"accessory"|"unknown",
          renderable:boolean},...]
}
SkyGeometry = {
 type:"lametric-sky",pixel:{width:integer1..4096,height:integer1..4096},
 triangle:null|{width:integer1..4096,height:integer1..4096},
 tiles:null|[{id:ResourceId,x:Number,y:Number,orientation:0<=a<360,
              side_length:PositiveNumber,side_source:"device"|"nominal"|"placeholder",
              shape:"triangle"},...],
 fidelity:"canvas"|"physical-tiles"
}
WledGeometry = {
 type:"wled",led_count:integer1..65535,
 matrix:null|{width:integer1..4096,height:integer1..4096,
              map:[integer-1..65534,...],source:"ledmap"|"device-matrix"},
 segments:[{id:integer0..255,start:integer0..65534,stop:integer1..65535,
            start_y:integer0..4095,stop_y:integer1..4096,
            grouping:integer1..65535,spacing:integer0..65535,offset:integer0..65535,
            reverse:boolean,mirror:boolean,reverse_y:boolean,mirror_y:boolean,transpose:boolean},...]
}
```

Hue resolves the selected entertainment configuration's channels, entertainment service/segment membership, lights and devices internally. channels.id is a stable local index, not an array guess or resource UUID; members preserve physical membership through local indices. Element kind/name/path_role and strip_order derive from validated device data plus reviewed private configuration; the public layout editor below only moves points. Gradient subdivisions remain distinct points. Device native x/y/z above are converted front-view x/depth/z with the stated signs; path is normalized screen x/y. No Sync Box bounds or commands are used.

Nanoleaf reads each controller's authenticated panel layout and global orientation. Preserve numeric panel IDs, positions and emitting control squares; known non-emitting accessories use renderable=false. Unknown shapes stay represented but refuse spatial start until classified safely. Sky direct (its initial route, §11 A8) reads the device's display and stream canvas dimensions; initial fidelity=canvas, tiles=null, pixel centers as samples. No verified physical-tile endpoint is established: physical-tiles requires a separately reviewed sanitized firmware schema/fixture, never an invented layout endpoint or inferred HA geometry. HA mode returns unsupported/home-assistant and null geometry/path; absence of a direct Sky key does not block HA. A logical canvas is explicitly labelled as such, not accepted as physical tile evidence.

**Layout/effects status matrix.** Non-null payload means a complete validated cached payload; revision is the canonical hash, and observed_at is its successful observation time. For effects, observed_at is the latest successful current observation with a complete cached list; the service separately retains the successful list-observation time for list validity. A current refresh never renews the list's validity. No timestamp-only hash changes. Canonical hashing uses UTF-8 sorted object keys, compact JSON, published rounded numbers, -0 normalized, specified array order; readers treat hashes as opaque.

| Surface / condition | status / reason | time, revision | payload |
| --- | --- | --- | --- |
| Layout fresh, age<=900 s | ready / null | both non-null | geometry/path complete |
| Layout older than 900 s, or transient failed refresh with valid cache | stale / null for age alone, device-unreachable for failed refresh | both retained | cached geometry/path; spatial Start refused |
| Layout no cache / missing auth, offline or invalid | unavailable / not-paired, device-unreachable or invalid-layout | both null | geometry/path null |
| Layout too large | unavailable / size-limit | both null | geometry/path null; spatial=false |
| Layout selected HA | unsupported / home-assistant | both null | geometry/path null |
| Layout with a non-zero global rotation whose direction is not yet confirmed for that device (§11 A2) | unavailable / orientation-unconfirmed | both null | geometry/path null; spatial=false |
| Layout unsupported function | unsupported / not-supported | both null | geometry/path null |
| Effects list age<=900 s and known current age<=30 s | ready / null | both non-null | complete items/current |
| Effects list age<=900 s, current observation age<=30 s but current unknown | ready / unknown-current | both non-null | complete items; current=[] |
| Effects list older than 900 s, current observation older than 30 s, or transient failed refresh with cache | stale / null for age alone, device-unreachable for failed refresh | both retained | complete cached items/current |
| Effects no cache / missing auth or offline | unavailable / not-paired or device-unreachable | both null | items/current empty, count=0 |
| Effects unsupported | unsupported / not-supported | both null | items/current empty, count=0 |
| Effects too large or unsafe bounded strings | unavailable / size-limit | both null | items/current empty, count=0; effects=false |

Listed-only does not prevent passive cache observations: apply the corresponding ordinary data row. If private policy also forbids that passive access, return unavailable/listed-only, null time/revision, null layout or empty effects. Status summaries equal detail summaries at the same revision; count is items.length. Layout ready window is exactly **900 s**, effects current 30 s, effect-list play validation **900 s**. For paired, reachable lights, asynchronous layout/list refresh starts are at most **300 s** apart and current/health refresh starts at most **10 s** apart, strictly inside their validity windows; §7 covers guard freshness and shared budgets. Refresh early enough to complete before expiry under normal reachable operation; only a successful observation renews validity, never a request, failed attempt or timestamp rewrite. Reader polling/presses do not trigger routine refreshes. An otherwise-supported required cache that is absent or not fresh refuses dependent playback with **503 cache-stale**; the separate Hue guard still uses sync-unknown. A size-limit layout instead refuses single-light spatial Start with **400 layout-size-limit**, distinct from request/body size-limit. Typed detail remains 200 unavailable/size-limit with spatial=false. Cache raw adapter reads (parser limit 1 MiB); never surface raw payloads.

**True point/byte ceilings.** At most **1150 path/layout points**, 256 panels, 256 segments, 256 Hue channels/elements, 4096 Sky canvas cells and 4096 matrix-map entries; the path ceiling also applies to occupied canvas/map cells. At most **1800 frame samples**. Both ceilings AND each complete encoded 128 KiB answer apply, so geometry metadata can lower the effective point limit. No partial maps, dropped samples or invented regular grids to evade a limit. led_count is physical count, not automatically a renderable sample count: grouping can reduce samples. WLED spatial output requires the final canonical sample set to fit layout and frame bounds before dispatch. **The two real WLED controllers' LED counts are unknown here: verify against the two real WLEDs at commissioning.** If the transformed counts/complete answers exceed either ceiling, expose layout reason=size-limit and refuse single-light per-point scene Start with layout-size-limit (house result reason=size-limit), retain independently validated whole-device native effects, and record the failed acceptance; do not assume these controllers fit.

### TV layout write and scene placement

POST /api/lights/layout is a library-lane transaction. Exact action keys are light:LightId, base_revision:LowercaseSHA256 and either points:[{point:PointId,x:0..1,y:0..1},...] OR reset:true, never both, plus contract_version and optional expect. It applies only to a direct Hue area (or its inactive direct layout), uses at most 256 unique known channel points and a 16384-byte body. points completely replaces the owner overlay; omitted points revert to device coordinates. Empty points is a valid clear. Each emitted path point says placed=owner iff that point has an overlay, else device. The device property in Path is required iff placed=owner and absent iff placed=device; it contains the underlying device-provided normalized x/y in the same fixed device box, so the reader can preview Reset to bridge before saving. It is read-only and never accepted in overlay writes. Other adapters return 400 unsupported. Written and returned x/y use the same normalized front-view device-bounds space and four-place number rule: x/y read equals x/y written exactly, with no second normalization. Owner moves recompute path positions only; aspect and the device bounds never change through an overlay. Reset/omission restores the published device coordinates. It is service-local, persisted privately with library state, **never a bridge write**. It cannot change kind, membership, strip_order, credentials or bindings. base_revision must equal the current effective layout revision and expect the committed library revision; either conflict is exactly 409 stale. Recheck both before durable commit. Reset clears only placement overrides; revisions may stay equal after a no-op while library_revision still increments. A device membership change invalidates obsolete overlay point references and spatial output until an explicit reviewed overlay/configuration repair, never silently moving them to different channels.

Placement rules are contract policy, not a claimed vendor algorithm. This contract governs; the mockup only illustrates it:

1. **Hue TV path matches the approved mockup.** strip_order runs from bottom left, up the left strip, across the top and down the right strip to bottom right. Each listed strip point occurs once, under a validated device/member order. Measure cumulative Euclidean distance in aspect-correct front-view coordinates along this physical polyline, then close it with a virtual bottom stretch right-to-left. Normalize by that complete perimeter: bottom left is position 0; a square has top left 0.25, top right 0.5, bottom right 0.75. Intermediate segments use distance, never angular rank. Play bars and the bulb under the TV have path_role=bottom and project to the virtual bottom stretch. Outer lights take the colour of the nearest point projected onto the physical three-sided strip polyline, with distance ties choosing the earliest perimeter position. No independent angular phase for outer lights. A missing/ambiguous strip backbone refuses invalid-layout, not a guessed circle. Every strip_order point must belong to a strip element; bottom points use the bottom stretch even if their source position is slightly above it. At a polyline vertex use the cumulative distance at that vertex; duplicate/coincident vertices have zero added length, and a zero total perimeter is invalid-layout. Owner point moves preserve this explicit sequence. Every published position is authoritative to readers.
2. Other 2D layouts use clockwise-v1: with center (0.5,0.5), p=fract(atan2((x-0.5)*aspect,-(y-0.5))/(2*pi)), top0, right0.25, bottom0.5, left0.75. Center p=0; coincident points share phase. Use rounded published positions for both service spatial evaluation and reader preview so they agree. No rank/n, nearest-neighbor tour or recomputed reader geometry.
3. WLED reads state/info and the controller's active LED map, never a secret-bearing full configuration. Require start<stop<=led_count; for 1D use start_y=0, stop_y=1, and for a matrix require start_y<stop_y<=height. Matrix map length equals width*height<=4096; every non-gap entry is less than led_count, with duplicate physical destinations refused unless they are the explicitly verified mirror/group expansion. Validate dimensions, active-map identity, exclusive segment membership and exact transforms. For a 1D segment [start,stop), let L=stop-start, G=grouping, S=spacing. Walk j=0..ceil(L/(G+S))-1; group j contains addresses start+j*(G+S) through min(stop,start+j*(G+S)+G)-1. Spacing LEDs receive no colour command. Canonical output samples are these nonempty groups, N=ceil(L/(G+S)); mirror shares colours between paired ordinals j and N-1-j, so distinct evaluator samples M=ceil(N/2) when mirrored, otherwise M=N. Expand each sample to all of its paired/grouped destinations in one batch. For each physical address a in a group, first compute t=(a-start+offset) mod L, then destination=start+(L-1-t if reverse else t). Apply this destination transform once, not again to colour phase; no preset or segment geometry change. Public seg:s:k enumerates the M canonical samples; all physical destinations stay internal. 1D x=k/(M-1), y=0.5 (M=1 gives x=0.5); position=k/M. Multiple disjoint segments enumerate s numerically, each using its own k/M. For 2D, apply transpose/reverse axes and offsets to the validated logical grid once, skip -1 map gaps, then apply group/spacing and mirror pairing on the resulting logical traversal. Distinct paired/grouped non-gap output sets are the samples; ambiguous/overlapping transforms refuse invalid-layout. A sanitized fixture must establish exact device-firmware ordering before enabling 2D grouping/mirror combinations; unknown semantics are unsupported. Never guess serpentine wiring or apply a map twice. Readers need only the published points/positions, not device transforms.
4. Pendant informational points are up=(0.5,0,0), down=(0.5,1,0), aspect1, placed=device, rule=pendant-v2. Actual lower phase remains solely the inherited settings.offset. For other moving colour lights evaluate the shared v2 curve at fract(u+published_position+offset/360), then apply v2 reverse and pingpong. There is one evaluator, no legacy branch.
5. Non-pendant still scenes use A→B with **vertical weight y, top to bottom**, independent of the moving perimeter/angle. They have no 12-o'clock or wrap seam. HA whole-light still uses A; all HA moving entities use p=0, with no configured per-entity positions. Pendant remains its fixed upper A/lower B and offset moving behavior, including on HA.
6. Pin layout revision per batch. A change invalidates queued output, rechecks membership/sync and replans at current phase under normal budgets. Never command newly discovered outputs automatically.

GET /api/lights/<id>/frame returns exactly {contract_version:3,light:LightId,frame:null|{sent:OtherSent,samples:[{point:PointId,colour:Colour},...]}}; pendant returns 400 unsupported. Colours are normalized output HS or CT: HS hue nearest-even to one decimal then modulo360 again, saturation nearest-even to four decimals; CT nearest-even integer. No position field. RGB adapters use the inherited xy-srgb-d65-v1 approximation and nearest-even 8-bit RGB, scaling brightness exactly once. Native effects have samples=[] and a non-null effect. A complete same-generation batch alone publishes samples/sent; frame is SHA256 of canonical {sent without frame,samples}. It is not a request concurrency token. Compare with status sent.frame; discard mismatches and refresh. Cache only the latest frame; no history/query route. HTTP response confirms intended-command acceptance, stream/MQTT handoff is not physical readback. Validate the complete frame bound BEFORE dispatch, never omit samples to fit.

**Shared preview fixture.** Both teams pin the same versioned sanitized {layout,scene,phase,settings,expected colours} data, using path.points[].position verbatim and four-place geometry. Required basic vector: square TV strip points bottom-left0, top-left0.25, top-right0.5, bottom-right0.75; still A=hue0/sat100 and B=hue120/sat100 gives top hue0, y0.5 hue60, bottom hue120, with no moving-path seam. Four-stop rainbow at phase0/offset0/forward/loop/transition100 gives hues0/90/180/270 at those four moving positions. Include a bottom bar, nearest-path outer light, rotated irregular panels, collapsed strip, WLED grouping/mirror/gap and HA entity:0 vectors. Keep unrounded ideal comparisons within circular hue0.05 degrees and saturation0.001; producer byte goldens separately pin sampled rounding/scheduler history. Preserve inherited numeric-boundary gaps as explicit producer validation work before claiming byte-exact cross-language pendant previews.

## 4. Effects and adapter command surface

GET /api/lights/<id>/effects returns exactly {contract_version:3,light:LightId,effects:Effects}.

```text
Effects = {
 status:"ready"|"stale"|"unavailable"|"unsupported", items:[EffectRef,...],
 current:[{scope:"all"|"segment:<n>",effect:EffectRef|null},...],
 observed_at:Time|null,revision:LowercaseSHA256|null,
 reason:null|"not-paired"|"device-unreachable"|"not-supported"|"unknown-current"
            |"size-limit"|"listed-only"
}
```

At most 512 items and 256 current entries, subject to complete-answer size bound; maximal strings can make a smaller catalogue the effective limit. Every item ID is unique within light+route, sorted by ASCII EffectId. Duplicate names are allowed. IDs have closed prefixes: nanoleaf:<64lowerhex>, sky:<64lowerhex>, ha:<64lowerhex>, or wled:<n> (n0..65535, canonical decimal). Hash IDs derive deterministically from the exact vendor selector bytes and adapter namespace, with collision detection; no sequential guesses, resource UUIDs or entity IDs. The private adapter keeps the exact selector lookup. Route-specific IDs are never silently translated by label. The optional fallback map is an explicit reviewed ID-to-ID map. EffectRef bound is 128+96 UTF-8 bytes and 467 encoded bytes; an overlong/unsafe vendor label/ID refuses the catalogue with size-limit, never truncates or invents a selectable label.

current scope is exactly all except WLED, which uses segment:<n> for configured segment IDs 0..255 without leading zero; no mixtures of all and segments. It is unique and ordered numeric segments. Current reference may be observed but absent from items, in which case it is not selectable. current=[] means unknown, not none; [{scope:all,effect:null}] means known no effect (analogous per-segment nulls on WLED). Unknown scope/selector is unknown-current, never guessed. Effects revision hashes canonical {items,current}; timestamps alone do not change it. To play, a listed **ID only** must have a successful list observation <=900 s old, refreshed asynchronously at most every300 s for paired, reachable lights. Cached preflight refuses a missing/expired required list with 503 cache-stale rather than blocking a reader request for an unbounded refresh. Unknown or stale current alone does not invalidate selection from a fresh list; it remains a separate observation state. Native effect play selects once, with current brightness/duration/end; no unsaved random-play feature or persistent effect creation.

HA catalogues use the intersection of exact effect_list selectors on all bound entities, mapped to ha: hash IDs. Current all is known only if every bound state agrees on that exact selector or known none; disagreement/missing observation is unknown-current. Missing effect support is distinct from empty supported list. A route change preserves stored ID mappings but refuses unrecognized IDs until remapped. No silent colour replacement for an unsupported effect.

| Adapter | Allowed direct reads/commands and gates |
| --- | --- |
| Pendant | Existing explicit MQTT subscriptions/publications only; preserve v2 handoff, receipts, noLocal, foreign stop, native-fade scheduler and captured settings. No effect catalogue. |
| Hue | CLIP v2 entertainment configuration/entertainment/light/device reads and ownership event stream. Guarded claim/release and reviewed DTLS HueStream v2 for direct spatial output. CLIP looks/control under rate budget, no continuous REST colour animation. No native effects catalogue in this version. Non-stealing busy/claim-race proof in §7 is mandatory. |
| Nanoleaf | Authenticated panel-layout/global-orientation/state/effect-list/current reads; runtime state on/off/brightness; effect select by exact private selector; one temporary static display bulk frame. Never add, display/add or persist a user effect. Emitting control square and installed Canvas firmware bulk envelope must pass a sanitized fixture. |
| Sky direct (initial, §11 A8) | Device apps/display/stream canvas reads; activate allowlisted installed lighting widget; own stream start/stop and LMSP. No arbitrary app action. Widget visibility absent means unknown current. Physical tiles/on-off/widget classification require installed-firmware evidence. Unknown external stream is busy/syncing, never stopped. The HA Sky route is optional and needs a reviewed binding and profile (§11 A7, A8). |
| WLED | State/info/effect list/active-map reads; runtime state writes to explicit allowed segments, native fx selector or ephemeral individual colours. Clear only service-owned freeze before native effects. Never presets, preset save/delete, playlists, configuration, segment geometry, Wi-Fi/OTA/security, reboot or live-data override, including during restoration. |

Nanoleaf temporary bulk syntax is N followed by one panelId 1 R G B 0 T tuple per emitting panel, space-separated decimal integers, numeric panel-ID order; sampled frames use T=0, independent master brightness. Synthetic two-panel example: {"write":{"command":"display","animType":"static","animData":"2 11 1 255 0 0 0 0 12 1 0 0 255 0 0","loop":false,"palette":[],"colorType":"HSB"}}. Pin the verified firmware interpretation before enabling output. Direct Sky uses only its verified stream canvas, fill_type=scale/render_mode=pixel/post_process=none; private stream sessions never escape. A native widget stays native, without opening a stream. No unverified on/off substitution through brightness zero, mode or screensaver edits.

These retained vendor surfaces are implementation contracts/gates, not independent proof of current hardware behavior. The builder must pin sanitized adapter fixtures and reviewed protocol libraries; a fake frame sink alone does not establish real DTLS or firmware interoperability.

## 5. Scene target detail, patches and durable library

CatalogueEntry is the inherited v2 entry **minus targets**, with exactly id,names,group,kind,colours,tempo,bri,transition,plays,direction,season,edited. groups are season/mood/nature/colour/mine; own iff group=mine iff OwnId. Visible entries stay factory group/order then own creation order; hidden entries are hidden built-ins in factory relative order. Seasons and factory defaults remain inherited. Owner names copy unchanged into en/de. A built-in is edited if root override exists OR its map differs from pendant/self; own entries stay edited=false. Reset affects root only, restore visibility only; both preserve maps.

GET /api/scenes/<id>/targets returns exactly {contract_version:3,library_revision:Revision,library_pending:boolean,id:SceneId,targets:TargetMap}. Hidden built-ins are readable; unknown ID is 400 bad-request. It reads committed data only. Compare library_revision with catalogue/house observations; refresh on mismatch. Status never embeds TargetMap, and a detail read is never evidence that a later write can omit expect.

TargetMap has at most 16 LightId keys, including mandatory pendant:{source:self}; it may retain removed-light orphans within that total. The complete response must fit 128 KiB, and the complete replacement write representation must fit 16384 bytes. New scenes initialize pendant/self only, and adding a configured light does not add mappings.

```text
SelfTarget = {source:"self"}
ColourTarget = {
 source:"colours",kind:"moving"|"still",colours:StopArrayOrTwoColours,
 tempo:integer2..3600|null,bri:integer1..100,transition:integer0..100,
 plays:"loop"|"pingpong",direction:"forward"|"reverse"
}
EffectTarget = {source:"effect",effect:EffectId}
```

Self uses the effective scene root. ColourTarget is a complete independently validated inherited recipe, not SceneInput (no name). EffectTarget carries **only the ID**, resolved to a validated exact current-route catalogue selector. No name, EffectRef, credential, entity or network destination is accepted. A known stale persisted ID may be saved offline but must be live validated before play. Colour mappings may be saved against configured capability ceilings offline. Type effects does not prohibit colour targets.

**Missing target means self for single-light select/Start. Only house Start treats a missing target as no command.** The root stays the pendant recipe; it is not a second house catalogue or scene kind.

POST /api/scenes/targets has exact action keys id:SceneId,targets:complete TargetMap. It replaces the map; pendant/self cannot be removed or changed. POST /api/scenes/target has exact action keys **{id:SceneId,light:LightId,target:Target|null}**, a per-light patch limited to **1024 bytes** including discriminator/expect. Null removes that mapping; pendant removal/change is 400 bad-request. Both use library lane, expect, pending and durable commit. The ID-only effect and bounded eight-stop recipe fit the patch limit at their type maxima. A full replacement remains available at 16384 bytes. Existing orphan entries can be preserved verbatim or removed; neither route invents/mutates an unknown light binding. A null patch may remove an existing orphan. Removing/reassigning physical identity requires private configuration review; never reuse an old LightId for another output.

Root create/update/override/reset/hide/restore/delete and SceneInput accept no targets member. SceneInput is exactly name,kind,colours,tempo,bri,transition,plays,direction. Create/select/Start are independent actions. Root updates/overrides/resets preserve maps. Hide/restore preserve overrides/maps. Active root/custom recipe edits preserve phase/timer/user settings, invalidate stale sends and repaint **only after durable commit**. New recipe defaults wait for explicit selection. Metadata/default-only edits have no illumination effect. An active effect-ID change selects its revalidated effect once after commit. Mapping removal detaches that light without a look; this differs from the explicit participation checkbox's then look (§6). A failed library transaction never cancels/repaints/detaches.

Delete/hide repairs every affected light in the same committed transaction: cancel its playback/pending looks/retries without a look, keep its existing lamp colour, choose visible rainbow else first visible entry else retain a known hidden selection idle. Preserve round/brightness/offset/duration/end; load only replacement transition/plays/direction as inherited. Clear any sent/frame naming the removed/hidden scene even if not selected. Clear a house run that names it, including members and run metadata, canceling only still-owned affected members. No dangling selected/sent/house scene IDs. All scenes may be hidden; Start then refuses. Random hover/recents/unsaved preview stay local; keep a random scene via ordinary create before playing it.

### One library lane and durable boundary

All scene routes, both target writes, layout overlay, per-light favourites/chosen, connection and participation share one global persisted Revision and one per-client library operation lane. Every durably committed transaction, **including no-ops**, increments once. Settings/play/house/pairing/observations do not increment it. Refuse further library transactions at the maximum with 400 bad-request until a reviewed migration; never wrap.

Optional top-level expect:Revision is server compatibility only; **v3 readers MUST send it on every library write and house Start**, including Undo and layout overlay. Check committed revision under serialization and again after rebase immediately before commit. Mismatch gives exactly 409 {"error":"stale"}, consumes a valid operation counter, and makes no library/light change. Undo uses the revision returned by the transaction being undone, never a later revision after an independent edit; conflict requires fresh user intent. House Start guards a mapping read, not a library mutation.

library_pending is runtime-only, true throughout staging/save/rebase of accepted unsettled library work. While true, all status/target/house reads expose only committed library/revision, never staged maps/settings/selection repairs. Publish committed revision/data/coupled effects atomically after durability, then settle pending. On definite refusal discard only that transaction and settle pending; committed-state repair can remain outstanding while pending=false and new library writes are refused. Settings/play/foreign/timer safety processing continues.

At most one library request is in flight per client; disabling until settlement suffices, no queue required. Uncertain transport/internal outcomes keep the lane open while fresh reads say pending=true; ignore older reads. Once false, compare revision AND intended data against pre-write state. Advanced revision alone cannot identify this client's write. Unchanged revision does not disprove a late in-transit request or restart. Settle unidentifiable outcomes explicitly unknown, never automatically replay or create a duplicate. Operation IDs are ordering, not exactly-once receipts.

One storage_version:3 snapshot has exactly storage_version,library_revision,settings,last_end,scenes,builtin_overrides,hidden_builtins,favourites,chosen,light_states,scene_targets,layout_overlays. Root stores retain inherited representations except own entries omit targets, whose sole stored authority is scene_targets. Non-pendant light_states values are exactly {settings,last_end,favourites,chosen,mode,fallback,house_enabled}; pendant is exactly {mode,fallback,house_enabled}. layout_overlays maps Hue LightId to {base_geometry:LowercaseSHA256,points:[{point,x,y},...]}; it contains no vendor identifiers, credentials or paths. Restore validates membership against current geometry before output; mismatch cannot silently apply an overlay to a new device. Historical light state/maps stay inactive. No running=true, pending flag, house run, sent frames, device bindings, raw responses, layouts/effect caches or credentials are stored. Missing state initializes per-light defaults/fallback=false, Sky direct (§11 A8), others configured mode, listed-only effective house_enabled=false; all playback stops. No auto-resume on restart/recovery/pairing/layout discovery.

Snapshot reads/writes are bounded to 2 MiB, regular private files only, no symlinks/special files or user-supplied paths. Preserve an exclusive no-overwrite unmodified v2 backup before the first v3 format write, retaining the v1 backup. V1 imports through agreed v2 conversion; v2 revision is retained; missing/v1 starts0. Import itself does not advance revision or write on read/startup. Refuse unknown versions, invalid revisions/corrupt complete candidates without partial import, silent repair or overwriting evidence; retain safe-idle behavior and fixed diagnostics. Rollback uses exact compatible artifacts/state and protects newer state.

One serialized snapshot writer covers library and background settings/end saves. Stage full candidate and coupled selection/house/lease effects privately; **fsync file, atomic replace, fsync directory** before 200/201 or publishing new data/revision/effects. Disk I/O stays outside controller lock. Rebase concurrent accepted settings/play/foreign/timer changes, recheck expect/references and persist the rebased result. Old saves cannot overwrite a newer library; dirty newer settings remain dirty. Never revive ended playback or stale callbacks.

Failure/deadline before durable acknowledgment returns exactly 500 {"error":"persistence-failed"}: discard the proposed transaction memory/effects, keep counter consumed and revision unchanged, return no create ID, and never retry that rejected candidate through a background saver. A deadline fence prevents an in-progress writer from later publishing a rejected transaction. A replace/directory-fsync failure may have left complete candidate bytes on disk; memory refusal does NOT prove disk rollback. Repair committed library at its **unchanged revision** plus independent current settings/end through the same writer. Refuse more library writes until repair is durable; keep settings/play safety processing. A crash before repair may load either complete candidate, the inherited explicit caveat. 500 internal is outcome unknown. Settings and play retain accepted in-memory semantics, no fsync/physical receipt promise.

## 6. HTTP routes, errors, timing and house actions

Retain exact peer/Host/Origin/Sec-Fetch-Site checks, same-origin boundary, X-Farbspiel:1, JSON content type, one decimal Content-Length, no Transfer-Encoding, queries/fragments, trailing slash aliases, network discovery or widened access. Responses are JSON/no-store/nosniff. GET is passive. Fixed error bodies have exactly {error:word}, never version/request/exception data. V3 enums/error words consistently use lowercase **kebab-case**; v2's frozen spelling remains in its separate branch. The historical X-Farbspiel header spelling is retained.

Every v3 POST includes contract_version:3; table action keys plus that discriminator, optional expect on library/house Start and optional expect_playback on light Start (A13) are its only keys. A nested recipe has neither. The unversioned compatibility exceptions are exactly legacy v1.1 settings subset/ranges, empty Start ({} or zero-length body), and Stop look warm/off/default without light metadata; they route to pendant and answer v3. No version-2 press enters the v3 branch. Unknown/wrong tags or other unversioned writes give 400 bad-request. Optional light defaults to pendant only on the inherited settings/start/stop/favourites/chosen routes; other per-light actions require it.

**Every HTTP answer completes within 3 s of complete request receipt.** Preflight uses cached observations and at most a bounded **2 s total** authoritative Hue guard read window; parallel reads on distinct controllers may share that window, with each controller's rate budget intact. No unbounded refresh/pairing/disk queue inside a request. Unready cached data gives the relevant fixed refusal by the deadline: otherwise-supported missing/expired required layout or effect-list data is503 cache-stale; a layout unavailable/size-limit is400 layout-size-limit for single-light spatial Start, while an oversized request body is400 size-limit. Neither refresh delay nor detail size is relabelled as a generic bad-request. Adapter observations refresh asynchronously strictly inside validity windows (§§3,4,7). Stop/default/off do not depend on unrelated layout or effect-list caches. Start/effect/house 200 acknowledges accepted intent, not completion of queued rate-limited physical commands. Pairing returns 202 promptly and finishes separately (§8). Library I/O must meet the same request deadline or refuse with persistence-failed under the deadline fence in §5. Other pre-acceptance budget exhaustion gives 503 deadline-exceeded; no late request acceptance. Reader transport timeouts remain uncertain and are never automatically retried.

Body limits: inherited settings/start/stop and other small actions 1024 bytes; root scenes/favourites/chosen 4096; full targets and layout overlay 16384. Target patch is 1024. Content-Length grammar is 1..4 decimal digits on 1024/4096 routes and 1..5 on 16384 routes, bounded BEFORE read; only legacy empty Start allows0. Byte limit refusal is 400 size-limit. Unknown fields/IDs/ranges/shape use bad-request. Every v3 reader sends X-Farbspiel-Op; the new actions require it server-side. Inherited root/settings/start/stop/favourite/chosen routes retain optional-header compatibility. Header is exactly random16lowerhex.counter1..999999999, no leading zero; at most32 clients with inherited LRU/restart behavior. Lanes settings/play/library are shared across all lights, with pairing per configured credential owner. Counters are consumed under serialization before semantic, stale-expect, route safety or persistence refusals; early boundary/parse/unknown-route refusals do not consume them. Reusing an operation returns409 stale, never its old result. No new busy/idempotency/replay guarantee.

| Method/path | Action keys or exact answer | Lane / success |
| --- | --- | --- |
| GET /api/status | StatusV3 | 200 |
| GET /api/scenes/<id>/targets | committed target envelope (§5) | 200 |
| GET /api/lights/<id>/layout | layout envelope (§3) | 200 |
| GET /api/lights/<id>/effects | effects envelope (§4) | 200 |
| GET /api/lights/<id>/frame | frame envelope (§3), non-pendant only | 200 |
| GET /api/house/status | HouseStatus | 200 |
| POST /api/settings | optional light, any subset of nine writable play settings | settings / 200 StatusV3 |
| POST /api/start | optional light, optional expect_playback (A13) | play / 200 StatusV3 |
| POST /api/stop | look:default/off (warm alias), optional light | play / 200 StatusV3 |
| POST /api/scenes/create | scene:SceneInput | library / 201 {id:OwnId,status:StatusV3} |
| POST /api/scenes/update | id:OwnId,scene:SceneInput | library / 200 StatusV3 |
| POST /api/scenes/delete | id:OwnId | library / 200 StatusV3 |
| POST /api/scenes/override | id:BuiltinId,scene:SceneInput | library / 200 StatusV3 |
| POST /api/scenes/reset | id:BuiltinId | library / 200 StatusV3 |
| POST /api/scenes/hide | id:BuiltinId | library / 200 StatusV3 |
| POST /api/scenes/restore | id:BuiltinId | library / 200 StatusV3 |
| POST /api/favourites | favourites:[six complete Favourite objects],optional light | library / 200 StatusV3 |
| POST /api/chosen | chosen:Slot,optional light | library / 200 StatusV3 |
| POST /api/scenes/targets | id:SceneId,targets:complete TargetMap | library / 200 StatusV3 |
| POST /api/scenes/target | id:SceneId,light:LightId,target:Target|null | library / 200 StatusV3 |
| POST /api/lights/layout | light,base_revision,points OR reset:true | library / 200 StatusV3 |
| POST /api/lights/connection | light,mode:direct/home-assistant,optional fallback:boolean | library / 200 StatusV3 |
| POST /api/lights/participation | light,enabled:boolean | library / 200 StatusV3 |
| POST /api/pairing/start | light | pairing / 200 {contract_version:3,paired:true} or 202 {contract_version:3,paired:false} |
| POST /api/effects/play | light,effect:EffectId | play / 200 StatusV3 |
| POST /api/house/start | program:visible SceneId,optional exclude:[unique LightIds],default[] | play / 200 or409 HouseAction |
| POST /api/house/stop | REQUIRED look:default/off (warm alias) | play / 200 or409 HouseAction |

No inventory/add route. GET /api/capabilities and unknown routes are404 bad-request. GET on a write-only route is404 bad-request. OPTIONS/boundary refusal is403 bad-request. Unsupported methods including PUT/PATCH/DELETE/HEAD/TRACE are501 bad-request. Detail IDs interpolate one validated ID segment, never user URLs/paths.

**Allowed error pairs per route.** B below means (400,bad-request),(400,size-limit),(403,bad-request),(500,internal). S means (409,stale), arising only from supplied operation order or expect/base/expect_playback conflict. P means (500,persistence-failed). C means (400,listed-only),(400,unsupported),(400,ha-unbound),(400,layout-size-limit),(409,syncing),(503,sync-unknown),(503,cache-stale),(503,not-paired),(503,needs-secret),(503,device-unreachable),(503,ambiguous-command),(503,mqtt-disconnected),(503,deadline-exceeded). mqtt-disconnected is pendant direct only; all safety words reflect the selected route. GET can use (503,deadline-exceeded), not S. The table is exhaustive for application routes; method/route errors above apply before dispatch. A route's success codes are exactly the main table.

| Route group | Allowed fixed-error sets / qualifications |
| --- | --- |
| All six GET routes | B + (503,deadline-exceeded); frame pendant also (400,unsupported). Detail unavailable/stale is normally a 200 typed envelope, not a transport error. |
| Settings | B,S + (400,listed-only),(400,unsupported) when brightness is supplied without capabilities.brightness; no physical preflight errors because preferences may save offline. A running change that cannot safely dispatch ends/suspends output under §7 without claiming delivery. |
| Start, Stop, effects/play | B,S,C. A hidden settings.program is400 bad-request. layout-size-limit applies only to spatial Start; cache-stale only when that action needs the missing/expired cache. |
| Root scene routes, target replace/patch | B,S,P; no physical preflight required. |
| Favourites/chosen | B,S,P + (400,listed-only). |
| Layout write | B,S,P + (400,listed-only),(400,unsupported); missing valid base layout is400 unsupported. |
| Connection write | B,S,P + (400,listed-only),(400,ha-unbound),(400,unsupported). |
| Participation write | B,S,P,C when joining/leaving an active run requires a safe preflight; otherwise B,S,P + (400,listed-only). |
| Pairing | B,S + (400,listed-only),(400,unsupported),(400,ha-unbound),(503,needs-secret),(503,device-unreachable),(503,not-paired),(503,deadline-exceeded). Credential-save/job failure remains paired=false; no library P. Adapter-specific 200/202 table is §8. |
| House start/stop | B + (503,deadline-exceeded) plus EXACTLY either 409 {error:stale} or409 HouseAction; never a different fixed 409 or fixed C error. Per-light route refusals use HouseAction results. Only Start accepts expect. |

Settings resulting-state validation is atomic; program selection loads transition/plays/direction defaults for omitted fields, with explicit values winning. Round/brightness change only if supplied. Pressing a scene sets settings.brightness to the scene's suggested brightness (reader selection sends program, effective bri when supported, transition/plays/direction, round only if non-null); preserves offset/duration/end. Readers omit brightness in settings/selection when capabilities.brightness is false; the producer refuses a supplied brightness with 400 unsupported. A later Light on therefore returns at that brightness. A missing map uses self for single-light. Create/update never select/Start. Existing phase and Start-based timer survive settings edits. A brightness edit during a scene applies from its next sent frame or batch (including the pendant's next MQTT batch); during a native effect it uses the adapter's supported brightness write without reselecting the effect. Brightness alone never restarts output or issues a new Start; timer, phase, started_at and ends_at are unchanged. Native effect settings update supported brightness/timer without rewriting selected program. Start resets the timer, preserves phase and clears old snapshots/end intents. Stop preserves phase, captures chosen default/off even idle; warm means default. Default (Light on / Stop with look default) uses chosen colour and settings.brightness (integer1..100 percent), mapped with the adapter's existing nearest-even native-scale rounding, wherever capabilities.brightness=true; otherwise it retains the previous brightness200/254 behaviour. It uses a two-second fade where supported; initial Warm is CT370. Foreign bare-ON fallback CT427 stays unchanged. Choosing a favourite never turns a lamp on. No prior-effect restoration promise.

Connection writes save only mode/fallback. Omitted fallback preserves its current value. Pendant accepts both modes. Selecting HA OR requesting fallback=true without a complete reviewed HA binding is400 ha-unbound; unavailable token/device may still save a configured binding, but later Start must refuse safely. No entities/hosts/refs/credentials are accepted. Durable route change cancels/drains owned playback without a look, no auto-resume. A refusal has no route/lease effect.

One per-light generation/lease serializes clients and transports. Higher accepted play operations supersede queued old intents. Start waits for pending settings in a reader; Stop/light-on/off do not. Keep one settings and one play request in flight with only newest unsent intent retained; never discard an already sent uncertain request. Every callback checks generation, route and sync guard. Foreign non-echo observations end owned output with last_end foreign/look none. Stop cancels local queued output even if its unsafe look later refuses; an error does not promise playback is still running. Listed-only refusals never alter its idle state. No recovery, sync end, pairing, reenable or poll automatically starts output except the explicit participation join below.

### House state and participation

```text
HouseStatus = {
 contract_version:3,library_revision:Revision,library_pending:boolean,
 running:boolean,run:RunId|null,program:SceneId|null,
 started_at:Time|null,run_library_revision:Revision|null,
 members:[{light:LightId,state:"running"|"ended"|"detached"|"failed",
           reason:null|"user"|"timer"|"foreign"|"opt-out"|"device-unreachable"|"syncing"
                      |"sync-unknown"|"cache-stale"|"not-paired"|"needs-secret"|"unsupported"
                      |"ambiguous-command"|"listed-only"|"ha-unbound"|"size-limit"},...]
}
HouseAction = {
 contract_version:3,status:HouseStatus,
 results:[{light:LightId,outcome:"accepted"|"skipped"|"refused",
           reason:null|"opt-out"|"excluded"|"no-target"|"not-member"
                      |"syncing"|"sync-unknown"|"cache-stale"|"not-paired"|"needs-secret"
                      |"device-unreachable"|"unsupported"|"ambiguous-command"
                      |"listed-only"|"ha-unbound"|"size-limit"},...]
}
```

HouseStatus members has at most16 unique entries, pendant first then LightId ASCII, never network/member order. A running member has reason=null; ended uses user/timer/foreign, detached uses user/opt-out, failed uses a listed safety/capability reason. run/program/started_at/run_library_revision are all null iff no accepted run exists; then members=[] and running=false. Keep completed history until a new accepted run, delete/hide or restart. running=true iff any still-owned member runs. run_library_revision captures mappings at acceptance, stays unchanged for later edits/joins. It is not an idempotency key. Independent play never silently joins.

House Start validates visible program, unique exclude IDs, optional expect and the full body before mutation. exclude may name configured IDs OR existing orphan targets of that scene; unknown arbitrary IDs are400 bad-request. Read committed mapping/participation only, preflight from cached route/layout/effects plus the bounded Hue guard, and recheck revision/membership/guard at acceptance. Stale expect produces fixed409 stale and zero commands/run replacement. Unguarded compatibility calls replan a changed committed snapshot within the same deadline or refuse deadline-exceeded. Pending data is never read as committed.

Results list every configured light once in status order; on Start append retained unconfigured targets in ASCII order, at most31 total (16 configured plus15 orphans). Listed-only always gets skipped/listed-only, before participation/exclude, with zero control. Other candidates skipped for opt-out/excluded/no-target get zero control. Orphans are skipped/excluded if explicitly excluded, otherwise refused/unsupported. Accepted reason=null; skipped has opt-out/excluded/no-target/not-member/listed-only; refused has one safety/capability reason other than listed-only. Missing/expired required cached data is refused/cache-stale; an unavailable/size-limit layout is refused/size-limit. At least one accepted =>200 HouseAction; all skipped =>200 no-op; none accepted with any refused =>409 HouseAction. If no Start member is accepted, preserve existing run. This is partial controller acceptance, not a physical all-or-nothing transaction. Runtime remote failure marks only that member failed and cancels its queued frames.

Accepted members select the effective mapped recipe/defaults and Start together: preserve duration/end/offset, load colour recipe tempo when non-null, bri/transition/plays/direction; effects use root defaults, preserving round if no tempo. Common initial phase is pendant's current phase if accepted, otherwise first accepted member's phase; preserve pendant phase and assign to newly accepted peers, then each advances at its own round. Timers start at common acceptance time; no wall-clock/device sync guarantee. House Start **while already running** creates a new run/intent, resets accepted members' timers and supersedes their queued work; previously owned members excluded/refused/skipped in the new run continue independently/detached, never off as cleanup. No accepted members leaves the old run unchanged.

House Stop requires look, even with no run; no run is200 no-op, with listed-only outputs skipped/listed-only and other nonmembers skipped/not-member. It addresses only currently running members still owned by that run and rechecks guard/participation. Nonmembers/independent/detached are skipped/not-member. Guard failures cancel local owned work, refuse the unsafe look with per-light reason; safe members may accept. A house409 is always fixed stale or HouseAction. Single-light Start/effect/Stop detaches before its new intent; other members continue.

**Participation checkbox, approved mockup behavior.** enabled=true while a house scene is running joins that light **at once** using the run's current mapped recipe/phase (missing map means no-target, so no join); preflight the join before durable commit and refuse an unsafe join without changing enabled. After commit establish membership and schedule immediately under normal rate budget, without waiting for another house Start. Preserve current phase continuity/common run phase, capture the member timer at join time, and keep run_library_revision unchanged. enabled=false on a running owned member ends it using that member's house **then** look: its current settings.end, default or off, with the chosen default colour captured at acceptance. Preflight that look, commit enabled=false, then cancel its generation and dispatch the guarded look; a guard race cancels local output and refuses unsafe illumination. This is an explicit checkbox intent, not background restoration. Mark detached/opt-out. Independent playback is unaffected. Enabling while no house runs merely changes participation, never starts. Listed-only cannot be enabled. Recipe target removal remains no-look detachment, not this checkbox action.

## 7. Sync safety, arbitration and service rate budgets

Budgets are service policy, not claimed universal vendor capacity. Share buckets per physical controller across logical lights, health reads, guard/poll/retry/pairing and control. Even spacing, capacity one/no accumulated burst, one request in flight/controller (event stream separate). Coalesce obsolete frames, never catch up an offline queue. Bounded preflight cannot reserve a future write permission across an external ownership change.

| Adapter | Service cap | Policy |
| --- | --- | --- |
| Hue | REST aggregate8/s, spacing>=125ms; light mutations6/s; area/group claim/stop mutations0.5/s (>=2s). Direct HueStream v2 <=20 frames/s. | No fast REST animation. Guard reads reserve capacity. Published v1-shaped guidance of about10 light/s and1 group/s is not a CLIP-v2 throughput guarantee. 20Hz is our cap. |
| Nanoleaf | HTTP2/s aggregate, static bulk animation<=1/s. | Layout/list scheduled every300s (900s validity); current/state every10s, never<5s. Explicit invalidation may refresh earlier. No repeated still/effect selects. |
| Direct Sky | HTTP1/s; LMSP<=10frames/s. | Display/current scheduled every10s, never<5s; catalogue/canvas every300s (900s validity), earlier on invalidation; no implication of REST stream rate. |
| WLED | HTTP2/s aggregate; bulk colour<=1/s. | State scheduled every10s, never<5s; static geometry/effect list every300s (900s validity), earlier on change. Never preset/config writes. |
| HA | Global service calls2/s, same logical light1/s, underlying controller's stricter budget also applies. | Filtered WS preferred; explicit entity polls>=5s each and aggregate2/s. No fanout burst. |

**Background freshness schedule.** For paired, reachable lights, refresh layouts and effect lists at intervals <=300s within their900s validity windows; current and health observations at intervals <=10s within their30s windows. Verified filtered events may supply those observations; a missing event is not a new successful observation. When a cached Hue guard observation is used, maintain verified ordered guard observations or background reads at intervals <=1s within its2s window, and still perform the authoritative serialized dispatch guard below. Guard staleness remains sync-unknown, not cache-stale. Schedule refresh work independently of reader requests and reserve its capacity in the same controller buckets, including when playback is idle. Leave margin for bounded I/O; never exceed a rate cap to catch up. If an admitted inventory/transport cannot keep the required observations fresh within those budgets, refuse dependent playback with cache-stale (or sync-unknown for a guard) until fresh data exists. Never fabricate freshness, silently extend a validity window, or fall back around the refusal. Listed-only passive refresh still obeys private access policy and never issues control.

Slow moving adapters sample the current shared ideal curve at I=max(adapter_floor,min(4,max(1,R/24))) seconds; floor1s for Nanoleaf/WLED, with HA/controller spacing further limiting. Hard scenes evaluate next output boundary subject to floor, skipping missed events. Do not invent a native fade: Canvas static T=0/WLED individual colours are instantaneous. Stream adapters evaluate current ideal curve each frame, Hue0.05s, direct Sky 0.1s. Still stream output repeats only to hold a verified owned stream; native effects select once. Pendant keeps the inherited target-aware native-fade scheduler, one-second floor, actual-horizon boundary rules, two-lamp receipts and latest-look priority. Short rounds can be undersampled. On throttle honor finite Retry-After up to60s, otherwise backoff1,2,4,8,16,30s. No animation backlog, automatic re-pairing or fallback around throttle.

Hue guard applies to single-light/house Start/effect/Stop/default/off and HA fallback:

1. Read the selected entertainment configuration and every overlapping allowed-member configuration, maintain ordered ownership events. External active streamer =>syncing. Never disclose credential-linked streamer identity. Refuse ALL illumination/claim/release/HA look writes while external sync is active; never control Sync Box, disable sync or stop another app.
2. Start/claim needs an authoritative observation <=2s old immediately before dispatch and healthy ordered events or equivalent serialized recheck. Required guard unknown/stale =>sync-unknown, even with reachable HA. A verified mapped HA binary sensor can serve as guard only after freshness/membership semantics are proved; a generic light state cannot.
3. An owned lease exists only after successful claim AND internal ownership verification. External takeover/event loss cancels frames/queued work immediately, ends foreign/none, never auto-resumes. Release only a lease still owned; own stream is not foreign.
4. **Non-stealing claim gate:** fresh read plus unconditional start is insufficient. The reviewed implementation/bridge must reject a busy other streamer including the claim race. If unavailable, direct entertainment Start remains400 unsupported; no invented compare-and-set endpoint or polling-based never-override claim. Builder/coordinator second opinion and busy/race fake evidence are required before enabling hardware.

Sky/WLED external realtime owners similarly refuse takeover; never stop an unknown Sky stream or set WLED realtime override. Trustworthy non-echo external ordinary state cancels owned animation rather than repainting over a person. Pending safe looks stay bounded by inherited priority/deadline and can never override external sync.

Route arbitration: selected home-assistant commands HA exclusively; approved passive direct Hue guard reads may coexist. Direct mode can use configured fallback only when direct is unavailable BEFORE any write and HA equivalence/ownership/guard pass. Never fallback around invalid input, listed-only, sync, missing geometry/effect support or backpressure. An ambiguous timeout may already have acted: quarantine ambiguous-command, cancel generation, reconcile safe observations; no blind second-transport repeat. A run stays on its accepted HA route when direct recovers; failback requires fresh Start after old work drains. Definitive mid-run failure can use HA only if old I/O is canceled with no late side effect possible; otherwise stop for fresh intent. No two routes paint one output; restart/recovery never auto-resumes.

## 8. Pairing, credential custody and closed HA calls

Pairing is a job of at most **30 s from the FIRST 202 response**, not from a later retry, button event or worker restart. Repeated presses while pending return202 without extending that absolute deadline. Initial POST answers within3s; all network operations and credential validation/save must finish before the job deadline. Completion publishes paired only after passive validation and durable private credential save. Expiry/failure cancels callbacks and leaves paired=false (or preserves a previously valid credential); no late job may create/replace a key. Already validated prerequisites return200 true without minting another key. Poll status, no job ID/token/intermediate payload. At most one job per configured credential owner; bridge areas share it. Clarification (no wire change): the attempt window is the same **30 s** for Hue link-button and Nanoleaf power-button jobs and starts at the first 202 of that attempt; a POST while that job is pending reuses it (202, same deadline, no second job); a POST after the job expired or ended false starts a fresh 30 s attempt. Sky, pendant, WLED and HA never answer 202 and have no attempt window. Jobs never flash/identify/switch a light. Listed-only is checked first for EVERY adapter.

| Adapter / mode | 200 paired=true | 202 paired=false | Fixed refusal possibilities, in addition to B/S |
| --- | --- | --- | --- |
| Pendant / direct | Valid MQTT authority, zero pairing mutation. | Never. | 400 unsupported for a pairing operation needing credential creation; 503 not-paired for absent/unvalidated authority; 503 device-unreachable for validation transport failure. |
| Hue / direct | Existing validated private app/client keys. | Start/reuse link-button-window job; local key creation/validation/save by service only. Poll<=once/2s, deadline30s. | 503 device-unreachable if job cannot start within budget; button-window failure ends job false. |
| Nanoleaf / direct | Existing validated token. | Start/reuse owner power-button-window job; service creates/validates/saves token privately. Poll<=once/2s, deadline30s. | 503 device-unreachable if job cannot start; unsupported firmware400 unsupported; expired window ends false. |
| WLED / direct | ALWAYS when configured, even unreachable; no auth, no mutation/read needed. | Never. | No adapter-specific auth error. |
| Sky / direct (initial, §11 A8) | Owner-provisioned key passively validated. | Never (service does not create owner key). | 503 needs-secret if key absent/rejected; 503 device-unreachable on validation transport failure; 400 unsupported for unverified function. |
| ANY adapter / home-assistant, including pendant/WLED/Sky | Valid authority, complete reviewed binding and passive validation. No direct key required. | Never (no token-creation job). | 400 ha-unbound if no complete binding; 503 needs-secret if authority absent/rejected; 503 device-unreachable on transport/entity availability; 503 deadline-exceeded when validation misses request budget. |

All rows may return400 listed-only before any action, and503 deadline-exceeded before job acceptance. Fixed403/400 boundary errors remain shared. Credential save failure within a button job never becomes success or a library transaction; finish paired=false and a safe fixed diagnostic, preserving old valid credentials. No pairing route accepts a token, upload, URL or cloud login.

Service-created credentials use a private service-owned directory, directory mode0700, credential file0600, umask077, exclusive/no-follow regular-file opens and same-directory file-fsync/replace/directory-fsync. Basenames derive only from configured nonsecret credential-owner identity, never a press/display name. Reject symlinks/special files/bad ownership/modes. Agent workers never read decrypted keys/tokens. Owner-managed HA/direct Sky authorities enter through the canonical credential store and approved encrypted deployment provisioning; no secret values, slot names or filesystem paths are public. If approved HA authority is unavailable, fake HA remains the path until the coordinator's ONE needs-secret item is resolved by the owner. Never copy another machine's token or edit encrypted files without explicit owner authorization.

The public API/log/metric/error/capture/snapshot/repository/history surfaces exclude authorization headers, private TLS/DTLS data, sessions, credential-bearing URLs, paths, raw auth replies and exceptions. Redact/allowlist BEFORE formatting, including Nanoleaf token-in-URL paths; suppress protocol debug logging. No pairing key prefix/fingerprint/length/username is public. Device refs are not credentials, but real inventory never enters public fixtures/history.

**Only lightycon originates this feature's HA commands.** Hausnetz calls lightycon only and never receives entity IDs or tokens. Bind 1..4 explicit reviewed HA light entities per logical light, pendant exactly two upper/lower, all non-pendant entities receiving the same whole-light scene phase. A private optional guard is a single verified binary sensor per Hue area. No all/area/device selector, wildcard, friendly-name search, aggregate containing unknown/protected outputs, auto-enrollment, script or automation call. HA non-admin/local-only account does not imply per-entity token scopes; lightycon enforces its binding allowlist and network boundary itself. Real entity IDs stay internal; samples use entity:<index>, and no per-entity positions exist in HA mode.

The HA adapter enforces this **closed network call table**; all other HA endpoints/commands are denied. Reads are passive and returned data is minimized before any public projection.

| Transport / operation | Exact scope |
| --- | --- |
| GET /api/ | Authenticated health only. |
| GET /api/services | Read light.turn_on/turn_off capabilities only; never invoke another domain. |
| GET /api/states/<entity> | ONLY individually allowlisted bound light entities; optional configured binary_sensor guard read. Never bulk states. |
| POST /api/services/light/turn_on | Literal nonempty explicit entity_id array drawn only from that logical light's allowlist, with supported brightness_pct, transition, and exactly one of hs_color/rgb_color/color_temp_kelvin/effect when needed. No extra selectors/fields. |
| POST /api/services/light/turn_off | Same explicit allowlisted light entity_id array; supported transition only. |
| WebSocket auth | Internal credential handshake; never logged/captured. |
| WebSocket subscribe_entities (§11 A6) | ONLY an explicit, non-empty entity_ids list containing the bound lights and optional verified guard (an omitted or empty list is never sent). Validate the subscription acknowledgement and the complete initial snapshot; merge compressed additions, changes and removals correctly; filter each incoming entity locally. Missing required entities or permissions fail closed. A reconnect requires a new acknowledged subscription and initial snapshot. Never unfiltered state_changed/subscribe_events/subscribe_trigger. |
| WebSocket unsubscribe_events / ping | Only own subscription IDs and keepalive; no service calls or state writes. |

No POST states, scripts, scenes, areas, device actions, token APIs, general template queries or WS call_service. Commands use REST light services only. Select supported HS, otherwise RGB; CT converts mired to bounded nearest-even Kelvin, otherwise inherited RGB approximation. Effect selects its exact private effect_list selector, no simultaneous colour. Apply brightness/transition only when supported, never invent a fade. Distinct pendant upper/lower colours need separate explicit calls or identical-payload grouping under shared budget; the logical frame completes only after all same-generation responses. HA-shaped200 changed-state arrays acknowledge acceptance, not physical delivery. Reconcile entity state/availability; unknown current/effect_list support/failed entity are distinct. HA spatial=false, layout unsupported/home-assistant. An HA Sky route (optional, §11 A8) needs no direct Sky key and never fabricates topology.

## 9. Fakes and reader QA

Builder supplies loopback-only injected transport/clock/storage fakes using real production v3 validators, controller, serialization, revision and persistence machinery. They never load production credentials or reach LAN/cloud devices. One per adapter: pendant, Hue, Nanoleaf, direct Sky (initial, §11 A8), WLED and HA; composed inventory includes TWO independent panel controllers and TWO independent strip controllers, with the second of each enforced listed-only. Sky starts on its direct route (§11 A8): needs-secret until the fake provisions a synthetic owner key, then pixel-mode streaming; an optional synthetic HA Sky binding exercises the HA route and its ha-unbound refusal. Public fixtures use generic names, synthetic references and no real inventory, entities, credentials or private deployment text.

The composed fake serves all six GET and all21 POST routes above, including target detail/patch and TV overlay. Pin separate exact full-v1.1/full-v2/full-v3 fakes; never relabel a v3 shape as v2. Exercise real isolated file/directory-fsync fault injection, not a browser-local map. Virtual time can advance without waiting real seconds. Shared layout+scene+phase vectors in §3 are a reader/producer artifact, not independently invented approximations.

| Fake | Required cases |
| --- | --- |
| Pendant | Explicit up/down MQTT receipts, retained/foreign/disconnect/noLocal failures, aliases and HA upper/lower alternative. |
| Hue | Button window, sanitized CLIP resources with private UUID-to-local-index translation, gradient channels, explicit strip backbone/bottom bars/outer lamp, owner overlays/reset/base conflicts, overlapping areas, external sync, event loss, busy/claim race, DTLS frame allowlist. Real protocol codec/library CI gate required separately. |
| Nanoleaf | Two independent button/layout/state/effect controllers, irregular rotated layout (orientation-unconfirmed before confirmation, ready after) and emitting control square, all three side_source cases (device, nominal from a zero report, placeholder for a zero report on a shape missing from the table) and unknown shape, temporary bulk parser rejecting persistent effect commands. Listed-only controller never pairs/drives. |
| Sky | Canvas versus unverified physical tile distinction, lighting-widget allowlist/visibility, direct stream/ownership as the initial route with needs-secret before the key (§11 A8), optional HA route with binding/profile refusals. |
| WLED | Two controllers, active-map gaps/serpentine, grouping/spacing/mirror/reverse sample counts, distinct per-segment currents; reject every preset/config/playlist/geometry/live-override write. Listed-only controller zero controls. Commissioning counts remain unclaimed. |
| HA | Closed calls only, explicit entity allowlists, filtered WS subscribe_entities (explicit list, acknowledged initial snapshot, compressed add/change/remove deltas, fresh subscription on reconnect) plus local input filtering, capability/effect intersections, unavailable/bad-token/membership/guard failures, accepted HTTP without state confirmation, ambiguous timeout/late callback. No entity IDs in public outputs. |

Fake-only POST /__fake/control accepts exactly {action:advance,seconds:0..86400}, {action:fault,light:LightId,kind:Fault}, {action:button,light:LightId}, or {action:reset}; replies200 {ok:true}. Fault enum is none/offline/unauthorized/throttle/external-sync/claim-race/timeout-before-write/timeout-after-write/disk-before-replace/disk-after-replace/disk-directory-fsync/layout-change/unknown-current, plus the additional QA-only kinds of §11 A5. Production routes are absent404. GET /__fake/capture returns exactly {events:[{light:LightId,operation:read|colour|effect|off|claim|release,at:nonnegative monotonic seconds,points:[PointId,...]}]}. No raw headers/URLs/payloads/credentials/session capture; payload assertions use typed nonsecret in-process command models. Reset clears only fake-owned temporary state.

## 10. Required evidence and handoff limits

The architect supplies document validation and a conservative size computation, not a working producer/fake or physical acceptance. Builders/readers must provide:

1. Exact closed schema/version validation, eight-key SceneInput, no targets in status/CRUD, six GET/21 POST routes, mandatory reader expect, operation lane/counter/refusal behavior, pendant aliases and settings.light. Independent pinned reader fakes and TWO consecutive compatible reader releases before the v3 producer switch, plus HNET-PLAN readiness; the separate v2 amendment remains on its own tickets/document.
2. Escaped-byte maxima and rejection boundaries: all status/create/house wrappers, 16 lights, 63 catalogue union, six favourites per light, non-null maximum sent EffectRef, target patch<=1024, full map<=16384, effects/layout/frame<=128KiB. Count grouping/mirror samples and verify the two real WLEDs' LED counts at commissioning; do not claim a guessed pass. No partial/truncated data or oversize dispatch.
3. Revision increments once including no-ops; pending only committed reads; expect/base races/Undo; no replay after unknown outcomes. Every durable write including overlays/maps/participation/connection crosses file-fsync/replace/directory-fsync; inject each failure/deadline/repair stage and concurrent settings/foreign/timer changes, with consumed operation IDs and no revived playback or leaked create ID. Preserve v1/v2 backup/compatible rollback and no write on load.
4. One route truth table, selected-route authorization versus independent direct_paired and health, reader no-store/log/export for DeviceRefs/light/element/effect names, listed-only addressed controls refused including pairing/shared destinations, house results skipped/listed-only with zero control and correct200 no-ops, no API unlock. Private configuration owner review is the only lifting mechanism. Public artifacts/history have no real names/addresses/entity identifiers, secrets, secret slots or local paths.
5. Geometry axes/signs/aspect, clockwise rotations/per-panel sizes/shapes, local Hue IDs, exact mockup strip path/nearest outer colour, bottom bar/bulb, vertical still blend without seam, authoritative rounded positions and shared colour vectors. Owner x/y round trips in fixed device bounds/aspect, owner-point device reset previews, side_source device/nominal/placeholder (nominal treated as real geometry, placeholder labelled, a missing or unknown side_source rejected), and orientation-unconfirmed with spatial=false; invalid-layout with null payload, spatial=false, single-light spatial Start (400, unsupported), house refused/unsupported, distinct reason and unaffected on/off, colour and effects (§11 A4). Any additional QA-only fake fault kinds are listed exhaustively with their reader-facing words, reachable only through /__fake/control, absent from production routes and answers, with the 13 original kinds unchanged (§11 A5). For §11 A7: every HA integration bound in the reference installation has an eligible, finite reviewed recovery profile and a qualifying observation path; one uncertain write clears under healthy conditions while playback stays stopped; a missing profile gives `ha-unbound` with the §2/§6 projection rules; restart persistence and suspected-late-write re-quarantine are demonstrated. Profile presence alone does not demonstrate recoverability. For §11 A8: the direct Sky initializes on its direct route; a missing or rejected key projects needs-secret under the ordered precedence; provisioning is private with no reader pairing UI; frames use pixel-mode streaming only; effects are not-supported; the approximate off is verified by a display read and a later Start restores brightness; the optional HA route refuses ha-unbound without a reviewed binding and profile. Physical row order and approximate-off behaviour on the installed firmware are commissioning evidence before enabling. For §11 A9: automatic repeated recovery with no permanent disable; windows 2×/4×/8× of S saturating at 600 s, and S above 600 s unchanged; reset after 24 hours; an unchanged repeated observation raises no further suspicion; a suspicion during a running window supersedes it, and a clearance from an older epoch that races a newer suspicion never clears the newer epoch; k persists across restarts; a running light ends with last_end foreign/none and no look; bounded log and journal entries. Layout fresh900s/stale/null matrix, refresh strictly inside validity windows under shared budgets, cache-stale versus layout-size-limit/body size-limit refusals, bounded geometry/frame answers, sample rounding, firmware transform evidence. Unknown topology remains unproven, not a fabricated pass.
6. Effects ID-only writes, bounded names/refs and prefixes, exact selector lookup/intersections, duplicate labels, stale list versus unknown current, scope grammar, safe native selection. All aggregate request/frame/rate/backoff counts include health/guards/pairing/retries. No fast REST animation, persistent effect creation or WLED preset/config write.
7. Hue non-stealing claim proof including race, fresh/missing/stale guards, external takeover and HA fallback. Until that implementation proof exists, refuse direct entertainment Start. Never disable sync/stop another owner. Direct Sky firmware/physical-layout/approximate-off support remains commissioning evidence (§11 A8).
8. House partial results, member/result order/max, orphans/exclude, guarded committed maps, no-target distinction, restart/replace-while-running, join-now/uncheck-then semantics, single-light detachment, no-look target removal, root reset preservation and delete/hide no-look repairs. No independent output is stopped by housekeeping of a run.
9. Pairing adapter/mode table and30s FIRST-202 deadline, durable private credential custody, no token in public/log/error/capture. Closed HA calls/filtered subscriptions enforced by service, no reader HA control, no entity IDs in any public shape, no silent fallback/failback or late ambiguous duplicate command.

Live QA belongs to a separately authorized coordinator/builder activity. Use fake HA until approved authority is provisioned. Any permitted real-light test must review explicit physical outputs, leave every allowed light as found, and skip unknown/write-only restoration state. All test/restore commands originate in lightycon, obey guard/ownership and never overwrite a later human intent. Listed-only outputs are excluded completely until their owner changes private policy. No script/preset/config edits, encrypted-file access or production-host lab workloads. This drafting run performs none of those actions.

Unresolved implementation evidence is explicitly bounded: Hue busy-claim behavior; installed Canvas temporary-display and WLED map/2D transform semantics; actual HA authority/bindings/filtered-observation support and restoration; direct Sky physical topology/approximate-off/widget classification. These are acceptance gates with safe refusals, not questions pending from this worker. No second opinion, hardware pass, pairing, implementation, push or deployment is claimed. The worker exits after local artifact validation.

## 11. Amendments after agreement

Recorded 2026-12-05 with the contract review group (reader side). The wire changes are listed here and applied inline above.

**A1. Panel side length source (§3).** Every Nanoleaf panel and every Sky tile object carries the required key `side_source:"device"|"nominal"|"placeholder"`:
- `device`: the device reported a side length above zero, and that value is published.
- `nominal`: the device reported zero, so the producer publishes the vendor's documented nominal side length for that shape type, in the device's own layout units. Readers treat nominal geometry as real geometry. The nominal table lives in the producer source, with its vendor source cited. As with any geometry, the layout revision follows the canonical hash of the published geometry: a table change alters the revision only when it alters a published value.
- `placeholder`: the device reported zero for a shape missing from the nominal table, so the panel draws with side length 1 device layout unit. Readers label such panels as placeholders.
The key is required because the shapes are closed. No v3 producer existed when it was added. Nanoleaf firmware 5.0.0 and later always reports zero, so `nominal` is the common case.

**A2. Unconfirmed rotation (§2, §3, §6).**
- **Scope and precedence.** This applies only to a direct-route layout that would otherwise be ready or stale. The existing rows win in this order: listed-only passive policy, `unsupported/home-assistant` for a light selected through HA, `unsupported/not-supported`, then the unavailable rows (`not-paired`, `device-unreachable`, `invalid-layout`, `size-limit`).
- **State.** When the converted global rotation of such a layout is not 0 and its direction is not yet confirmed for that device, the layout is `unavailable / orientation-unconfirmed`. Time, revision, geometry and path are null, and the light's capability `spatial` is false.
- **Confirmation.** Confirmation is a private configuration change, not a route, like adding a light. A layout at rotation 0 is unaffected.
- **Refusals.** A spatial Start on such a light is `(400, unsupported)` from the existing set C. In house results the member is `refused` with reason `unsupported`. Nothing else is refused: on/off, colour and effects keep their ordinary rules.
- **Readers** show that the layout appears after pairing and confirmation.

**A3. Size bound.** `side_source` adds at most 28 encoded bytes per panel or tile object: `,"side_source":"placeholder"`. That is at most 7,168 bytes for 256 panels in a layout answer. Status is unaffected, because geometry is not part of status. The complete-answer bound of 128 KiB and the required serialization check before spatial play (§3, true point/byte ceilings) stay unchanged. The added bytes can only lower the effective point limit, never exceed the bound.

**A4. Invalid layout refusals (§3, §6).** A layout with reason `invalid-layout` (status `unavailable`, null time, revision, geometry and path) refuses spatial work exactly like `orientation-unconfirmed`:
- the light's capability `spatial` is false;
- a spatial Start is `(400, unsupported)` from set C;
- a house member is `refused` with reason `unsupported`;
- on/off, colour and effects keep their ordinary rules.
The reason value itself stays `invalid-layout`, so readers can tell it apart from `orientation-unconfirmed`. `cache-stale` remains reserved for missing or expired caches, which an invalid layout is not: it needs a reviewed repair.

**A5. Additional QA-only fake fault kinds (§9).** The fake's `/__fake/control` may accept fault kinds beyond the 13 listed in §9, under these conditions:
- **Listing.** They are listed exhaustively in the repository's fake documentation (`docs/fake-v3.md`), with every reader-facing state and error word each kind produces.
- **Reach.** They are reachable only through the fake's `/__fake/control`. They are never part of the production service's routes, answers or configuration.
- **Unchanged originals.** The 13 kinds of §9 keep their meaning.
- **No new wire shapes.** Each additional kind only drives the fake into states and refusals this contract already defines.

**A6. HA subscription (§8).** The HA call table's subscription row is `subscribe_entities` with an explicit, non-empty entity list, as written in §8. It replaces `subscribe_trigger`, which requires an administrator user; the HA user lightycon uses is deliberately not an administrator.
- Guard freshness is unchanged. A WebSocket ping/pong proves transport responsiveness only and never renews a guard observation.
- In HA mode the Hue sync guard uses the approved direct Hue guard reads (§7). Without them, Start is `sync-unknown`; `direct_paired=false` already tells the reader why.
- The §9 fake requirements follow the same row.
- No reader-facing field changes.

**A7. Availability relaxation for uncertain writes (§7).** An uncertain write quarantines the affected output (§7: quarantine, cancel, reconcile). Strictly, no HTTP device can prove that an old write can no longer act, so this amendment permits one named recovery sequence. It is an **availability relaxation, not an ordering proof**, and it is acceptable because the worst case for lights is a wrong colour or power state, which a later qualifying observation shows when the state is observable and survives until observed (adapter interface R2/R4). One accepted consequence (A9): a real late write can end a run, after which playback stays stopped until a new Start.

The sequence, normatively specified in the repository's adapter interface document (section "Recovery relaxation, HA correlation and playback ownership"):
1. A late reply within a drain window reclassifies the dispatch: 30 s for direct devices, 60 s for HA.
2. Otherwise the connection is closed abortively.
3. A device-class window follows: WLED 3 s, Nanoleaf 5 s, Hue bridge 5 s; for HA, from the bound integration's reviewed profile.
4. A full evidence observation started after the window clears the quarantine.

Constraints:
- **Playback stays stopped.** There is no automatic resume, no replay of the uncertain command, no mid-run failover and no bypass of ownership guards.
- **Suspected late writes.** A suspected late write within the 10-minute diagnostic period re-quarantines the output. The relaxation then runs again with a backed-off window (§11 A9); it is never disabled.
- **Reader view.** The reader sees the existing words: `ambiguous-command` while quarantined, under the existing ordered precedence (listed-only, external sync and guard states keep priority), and the light becomes controllable again after clearance.
- **HA profiles are part of the binding.** A reviewed integration profile is part of the "complete reviewed HA binding" (§2, §6).
  - Without a reviewed profile for its integration, a light's HA route is unbound:
    - selecting HA mode or requesting HA fallback is refused with `400 ha-unbound`; per §6 the refusal has no route or lease effect;
    - `blocked:"ha-unbound"` appears only where §2's route truth already projects it, i.e. when HA is the selected or chosen route, under the ordered precedence;
    - a healthy direct light whose fallback request was refused stays as it was, for example ready with `blocked:null`.
  - Such a light is never left quarantined without recovery, and readers can show that its HA route needs a check.
  - lightycon ships reviewed profiles for every HA integration it binds in the reference installation: Hue, Nanoleaf and WLED where HA mode or fallback is configured, and a Sky integration only where a reviewed HA Sky light binding exists (§11 A8).
- **Restarts.** A device restart replaces the window only under an adapter-specific reviewed barrier. A lightycon restart preserves unresolved quarantine.

**A8. The Sky's initial route (§2, §8).** In the reference installation, Home Assistant exposes no light entity for the LaMetric Sky; its HA integration covers other LaMetric devices only. So the earlier "Sky initially selects HA" premise does not hold.
- **Initial route.** The Sky's initial route is direct, with `pairing:"owner-secret"` and its device API key as the owner secret.
- **Before the key exists.** Until the key is provisioned, the Sky's state is `needs-secret` and its connection shows `blocked:"needs-secret"`, both existing words. No pairing button or key field is offered to readers: the owner secret is provisioned privately.
- **Optional HA route.** The HA route for the Sky stays optional. It is eligible only where a reviewed HA Sky light binding, with its integration profile (A7), exists; otherwise HA mode or fallback for the Sky is `400 ha-unbound`.
- **Capabilities on the direct route:**
  - frames and colour use the device streaming protocol, in pixel mode;
  - `effects` is false (`not-supported`) until a reviewed firmware fixture proves an effect surface;
  - **Approximate off.** The device API documents no screen-off. For the direct Sky, `on_off` is `true` once the display endpoint is validated, and "off" is defined as: stop any lightycon stream, then set manual brightness to the device's reported minimum (`brightness_limit.min` when present, else `brightness_range.min`), verified by a display read.
    - Lightycon records the previous manual brightness privately.
    - A later Start or default look restores the intended brightness before streaming.
    - Readers present the Sky's off as a minimum-brightness approximation.
    - If the display endpoint cannot be validated, `on_off` is `false` and off looks are `(400, unsupported)`.
- **Unchanged.** No wire shape changes. The §9 fake's Sky route follows this amendment.

**A9. Suspected late writes back off; nothing locks permanently (§11 A7).** A device usually cannot tell a delayed old write apart from a person's identical change, such as a lamp switched off in a vendor app. A suspected late write therefore never disables recovery.
- **One incident per transition.**
  - A suspicion requires a *new* observed transition into a state that matches the cleared uncertain command.
  - The triggering observation becomes the post-clearance baseline.
  - The same unchanged state observed again is never a further suspicion, including the state seen by the next recovery's observation.
  - Each cleared uncertain command can raise at most one suspicion.
- **Effect on a running light.**
  - If the output was playing, the run ends with `last_end` `{reason:"foreign", look:"none"}`, the existing reason for a change made outside lightycon. No look is sent and nothing overrides the observed state (R4).
  - After clearance, playback stays stopped (no automatic resume); a new Start works again.
  - Readers show that the run stopped because the light changed outside lightycon and that a new Start continues it, for example: "Stopped because the light changed outside lightycon. Start again to continue."
- **Re-quarantine.** The output is re-quarantined (`ambiguous-command`, under the ordered precedence) with a new quarantine epoch. The suspicion is recorded as a bounded log and journal entry, without asserting its origin.
- **Backed-off window.**
  - The next relaxation's window starts at the moment of the suspicion, not at the original abortive close, and lasts `W_k = max(S, min(2^k × S, 600 s))`. k counts the suspicions since the last reset (k = 1, 2, 3, …) and S is the output's normal window (device class or HA profile).
  - The backoff never shortens S; it lengthens a short window up to 10 minutes. The 600 s cap applies to the backoff only: clearance still requires the qualifying observation, and an output whose S exceeds 600 s waits at least S.
  - Work already sent in the new epoch is accounted for as in A7.
  - A further suspicion during a running window starts a new epoch; observations or clearances of the older epoch are discarded.
- **Reset and persistence.**
  - k resets to 0 after 24 hours without a suspected late write for that output.
  - k, the time of the last suspicion and the current epoch are persisted with the output's recovery state.
  - After a restart they are restored, never reset. Elapsed time is judged with a fresh monotonic origin from the restart, without reusing the previous process's clock; when unsure, the restart time counts as the last suspicion.
- **Never disabled.** Nothing disables the relaxation pending review, and no state is permanent. Repeated suspicions show up as a pattern in the log for a human to look at.
- **Reader view.** Readers see the existing words; there are no new fields.

**A10. No-profile pendant ambiguity recovery.**
- **Scope.** The direct pendant only, and only while no Z2M recovery profile is attested. A7/A9 profile recovery stays unchanged.
- **Window and clearance.** After an ambiguous command, quarantine holds for at least 600 s. After that, the next explicit owner intent that writes full state (Start, a look, power) clears quarantine and is sent. Background ticks, refresh, foreign observations and pairing never clear it.
- **No automatic resume and no replay.** Nothing is published automatically when the window expires; the clearing intent is the full-state write and is sent once.
- **Weaker guarantee.** A late write could still land after the window, as in v2.
- **Restart.** A restart inside the window keeps the quarantine and its remaining time. After the window, the quarantine stays armed for the next intent. Clock uncertainty never shortens the hold.
- **Reader view.** `blocked=ambiguous-command` while held, then the normal state. No new field or word.

**A11. No-profile pendant OFF-report detection.**
- **Scope.** Pendant, no-profile only.
- **Detection.** A nonretained device state report of OFF for an owned lamp during a run ends the run as `{reason:"foreign", look:"none"}`. Reports before the first owned frame or while idle do not cancel work. Ignore OFF reports for a lamp until 1 s after each of the service's own OFF writes to it is handed off, plus that write's transition clamped to 1-2 s: 2 s for the correction OFF, 3 s for the 2 s OFF looks, never more than 3 s. A person's OFF inside this window is ignored. This is harmless: the window only follows the service's own OFF, and a /set from the person is still detected. This includes after a quick Start; a missing transition counts as 0. Another sender's OFF is reported late as well: after its OFF or TOGGLE `/set` command for a lamp, ignore OFF reports for that lamp while a run owns it, until 2.7 s after the command arrived (the 0.7 s debounce plus the 2 s correction window). Where the service's own window also applies, the later end counts. Every new command still ends a run at once, also inside the window; only a late report cannot end a run started after its command. The price: an OFF known only from a report, without a /set, is ignored inside the window, so a run started in between continues. A report ignored only by this window remains evidence for a pending correction, as while idle; a report inside the service's own window is still dropped entirely.
- **Pending correction.** A report alone publishes nothing and never resumes playback. Under M1, an OFF report suppresses that lamp's pending one-time correction (OFF or bare-ON) only if no later ON report for that lamp arrives before the correction is due. A later ON report within that window exposes a late-frame race and permits the single correction. Reports do not extend the debounce, record another end, or create another correction; at most one correction per lamp, never a loop. A person's later ON command still supersedes the OFF summary under M1.
- **Detection only.** No wire change and no new reason word; this is one more trigger for the existing foreign stop.


**A12. Default-look and live brightness.**
- **Default look.** Stop with `look=default` ("Light on") uses the light's `settings.brightness`, integer 1..100 percent, wherever `capabilities.brightness=true`. Map to the active adapter's native scale with its existing nearest-even rounding; Hue/HA use percent, pendant uses 0..254, Nanoleaf 0..100, WLED 0..255. Direct Sky applies A12 brightness only by scaling its streamed pixels exactly once, for default looks and scenes alike. A12 never writes display brightness or replaces the private A8 baseline; only the existing A8 approximate-off/restore path writes the display, with unchanged request counts. Lights without brightness support retain their previous behaviour. Chosen colour, initial Warm CT370, supported two-second fade and foreign bare-ON fallback stay unchanged.
- **Scene selection.** Where supported, pressing a scene sets `settings.brightness` to the scene's suggested brightness under the existing reader selection rule; a later Light on returns at that brightness. Readers omit brightness in settings/selection when capabilities.brightness is false; the producer refuses a supplied brightness with 400 unsupported.
- **Live edits.** A POST `/api/settings` brightness change during a scene takes effect from the next sent frame or batch, including the pendant's next MQTT batch. A native effect uses its adapter's supported brightness write, without reselecting the effect. Timer, phase, `started_at` and `ends_at` are unchanged by brightness; no restart and no new Start. Only a brightness-only edit takes this live-write path; non-brightness edits to a mapped effect retain the existing scene re-queue behaviour.
- **Capability.** `capabilities.brightness` is a boolean, always present on every `lights[]` row, including the pendant (whose capabilities live on its Light row, not the top-level playback aliases). It is true iff the ACTIVE route can set brightness: pendant MQTT, direct Nanoleaf, bound direct Hue, WLED, and verified direct Sky canvas; HA only when every bound entity supports brightness and the closed service surface accepts `brightness_pct`. `brightness` is false on rows whose state is `listed-only`, `unsupported` or `unpaired`, and true ONLY when `connection.active` is non-null (an active route exists). The producer derives these invariants in status projection. An HA on/off-only entity reports false; direct support never leaks into an active HA route.
- **Refusal and compatibility.** POST `/api/settings` supplying brightness when this capability is false returns 400 `unsupported` (listed-only retains its earlier 400 `listed-only` precedence). This also applies to v2-shaped, unversioned pendant settings requests: an unpaired or HA-unbound pendant refuses supplied brightness with 400 `unsupported`. Other scene-start brightness semantics are unchanged.
- **Producer conservatism.** HA requires both every bound entity's brightness support and an explicitly advertised `brightness_pct` field on `light.turn_on`; entity support alone is insufficient. Direct Sky retains its verified `fill_type=scale`, `render_mode=pixel`, `post_process=none` canvas. Pixel brightness is scaled exactly once, independently of display brightness; A8 display limits and verified off/restore still apply.
- **Deployment order.** Per the §1 two-release rule, the producer emitting `capabilities.brightness` MUST NOT deploy until both the active reader release and its automatic-rollback predecessor accept that key. A rollback to a pre-A12 producer is reader-tolerated. Reader/fake rollout gates remain in force.

**A13. Conditional light Start.**
- **Key.** POST `/api/start` accepts one optional top-level key `expect_playback`, exactly `{running:boolean, playing:"scene"|"effect"|null, program:SceneId}`. Missing or extra inner keys, wrong types, a null object, a SceneId outside its grammar, or a combination StatusV3 can never publish (running=false with non-null playing, or running=true with null playing) is 400 `bad-request`. `program` receives grammar validation only: an unknown ID simply cannot match, and a hidden ID can match a stopped light that retains that hidden selection, after which the ordinary Start rule still refuses the hidden selection with 400 `bad-request`. Only the versioned v3 Start accepts the key; the unversioned empty-Start exception carries no keys. The 1024-byte small-action body limit is unchanged.
- **Compared tuple.** The addressed light is the Start's `light`, or the pendant when it is absent. For OtherPlayback the tuple is its `running`, `playing` and `settings.program`. PendantPlayback has no `playing` field, so its tuple is `{running, playing: "scene" if running else null, program: settings.program}`; this normalization adds no status field. Equality is current-value equality of the whole tuple on the producer's local state, not a single-use token: a change away and back to the same tuple, a pending refresh, a foreign end still in delivery or any other unobserved physical change is not detected. An independent effect compares as `playing:"effect"` with the retained non-null `settings.program`; a mapped native effect compares as `playing:"scene"`.
- **Check points.** After full body validation and the listed-only refusal, the producer compares the tuple once before any set-C preparation (preflight, guard read, route selection). It then performs a final acceptance step, with no device dispatch and no blocking I/O, inside the per-light critical section in which the Start becomes the light's current operation, at exactly the point where an unconditional Start does: check the original deadline (a request already past it is refused before anything is settled), capture the acceptance time, apply the addressed light's timer end if it is due at that time, recompare, and only then apply the remaining ordinary Start rules (the hidden-selection refusal, any set-C refusal) or commit the Start. The step processes nothing else: no other light's timer end and no foreign end. A foreign end counts for either comparison once the producer's existing event processing has applied it to local state, which is the state StatusV3 reports; an end that a device has reported but the producer has not yet applied is still in delivery and, like any unobserved physical change, is not detected. Applying a due timer end here is the same local end processing that the producer's periodic maintenance already performs under the same lock, which may include a transport's single nonblocking close; it never dispatches a look. Every mutation of the compared state (play operations, settings, house actions, timer and foreign ends, committed library repairs) serializes with that step. A mismatch at the first comparison wins over every later refusal; a mismatch at the final step wins over the hidden-selection refusal and any set-C refusal an equal Start would receive there. A request refused before it reaches the final step (controller wait, admission or deadline) returns that refusal after the first comparison only: that path settles no ends and makes no second comparison, so beyond the preflight effects an unconditional Start would equally have had, it changes no other request's state. After acceptance, queued dispatch uses the normal generation, route and ownership fences; it never re-evaluates the expectation against the Start's own changes. A foreign end still in delivery at that moment, or arriving later, is handled by the existing delivery path with its existing fences, exactly as around an unconditional Start; the step never takes, holds or re-routes one. For a mapped native effect the Start becomes current when it is admitted to its dispatch; the dispatch itself, including its existing interaction with concurrent settings or maintenance, is the unconditional Start's behaviour and outside A13.
- **Mismatch.** Any difference returns exactly 409 `{"error":"stale"}`, the existing S pair, with the operation counter consumed exactly as for every other refusal after a valid counter. The rejected Start causes no playback, lease, timer, library or dispatch effects, supersedes no queued intent and changes no house ownership; the only exception is a pending end-look cancellation its preflight already made, as described below. A timer end applied for the comparison was independently due: it keeps its normal effects and is never rolled back, and its look follows its existing guard and dispatch rules. Equality proceeds as an unconditional Start, including any set-C refusal, with one deliberate difference: it never supersedes or coalesces another queued request (each queued request keeps its own outcome). Pending end looks are cancelled exactly as by an unconditional Start of the same request, at every preflight the conditional Start actually reaches: a conditional Start whose first comparison matched runs the unconditional pre-admission preflight, which cancels them, and that cancellation stands even if the Start is later refused (by the final comparison, the hidden-selection rule, a set-C refusal or the deadline), just as it stands for an unconditional Start refused after its preflight. A Start refused at the first comparison never reaches preflight and leaves pending looks untouched; a Start refused at the final comparison never reaches the post-admission preflight, so a look queued by another writer during its wait stays pending. In every other respect an accepted conditional Start is the unconditional Start of the same request, including its timestamps and phase origin: the acceptance time decides only whether the addressed light's timer is due.
- **Absent key.** Behaviour is unchanged. No status field, golden or error code changes; the route error table already lists S for Start.
- **Scope.** Light Start only. House Start keeps `expect:Revision`; Stop, settings, effects and house routes are unchanged.
- **Readers.** On 409 stale a reader shows its existing stale result and re-reads status; it never retries automatically, because new user intent is needed. A 400 `bad-request` from a producer without A13 is never followed by an automatic unconditional Start.
- **Deployment order.** There is no capability flag: the status schema is closed and there is no capabilities endpoint. Per the §1 two-release rule in the reverse direction, readers MUST NOT send `expect_playback` until both the active producer release and its automatic-rollback predecessor accept it. A producer without A13 refuses the key with 400 `bad-request` under the closed key rule. Rollback floor: while any reader sends `expect_playback`, the producer MUST NOT roll back below the first A13 release; to go lower, roll the reader back (or switch its sending off) first. Fakes implement A13 with the same validation, check points and refusal. Reader/fake rollout gates remain in force.
- **Evidence.** Producer and fake tests cover:
  - acceptance: an equal tuple gives 200, for the pendant (normalized tuple) and for another light;
  - mismatch with valid tuples only: stopped vs running, scene vs effect, and a different program each give 409 stale, with playback, timer, queued intents and house ownership unchanged;
  - ends: a timer end or an observed foreign end between the client's read and the Start gives 409 stale, including a timer end that becomes due during set-C preparation and a foreign end that the producer applies during it; the end itself keeps its normal effects; a foreign end still in delivery at the final step leaves the outcome that of an unconditional Start;
  - concurrency: two clients expecting a stopped light, with otherwise successful preflight, give exactly one acceptance; two clients expecting the same running tuple may both be accepted; a settings or house action that leaves the compared tuple different at the final step gives 409 stale; tuple-preserving changes (an A12 brightness-only edit, a same-scene house restart) and changes away and back are not stale causes;
  - precedence and counters: a first-comparison mismatch beats every later refusal and a final-step mismatch beats the hidden-selection and set-C refusals of that step; a request refused before the final step settles nothing; a conditional Start supersedes no queued request; one refused at the first comparison leaves pending looks untouched; after a first-comparison match, look cancellation equals the unconditional Start's at each preflight actually reached, including when the Start is refused later; a final-comparison refusal never reaches the post-admission preflight; the counter is consumed on mismatch and on equality followed by a set-C refusal; listed-only keeps its 400 precedence; an equal hidden stopped selection gives 400 bad-request;
  - effects: an independent effect compares with its non-null settings.program; a mapped effect compares as scene;
  - compatibility: an absent key keeps the existing goldens; every malformed shape and the key on any other route, on an unversioned or a version-2 Start gives 400 bad-request; the 1024-byte boundary is unchanged;
  - fencing and routes: an accepted conditional Start is superseded by a later higher operation like any Start; a committed library repair racing preparation is caught at the final step; checks and refusal precedence hold on direct, HA and eligible fallback routes.
  Rollout evidence (two compatible producer releases before readers send, rollback floor) is recorded on the owning tickets, not in unit tests.
