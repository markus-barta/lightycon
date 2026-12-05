#!/usr/bin/env python3
"""Offline wire capture and exhaustive comparison against the frozen v1.1 pin.

No broker, credentials, subprocess or network access. The old implementation is
test evidence only; the production controller never imports it.
"""
import hashlib
import importlib.util
import itertools
import json
import math
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def digest(value):
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def fields(a, b, prefix="", scene=None):
    if isinstance(a, dict) and isinstance(b, dict):
        return [v for k in sorted(a.keys() | b.keys())
                for v in fields(a.get(k, "<absent>"), b.get(k, "<absent>"), prefix + ("." if prefix else "") + k, scene)]
    if isinstance(a,list) and isinstance(b,list):
        return [v for i in range(max(len(a),len(b)))
                for v in fields(a[i] if i<len(a) else "<absent>", b[i] if i<len(b) else "<absent>", prefix+f"[{i}]", scene)]
    if a == b and (type(a) is type(b) or (type(a) in (int,float) and type(b) in (int,float))):
        # JSON numeric representation changes are reviewed separately.
        return [] if json.dumps(a) == json.dumps(b) else [dict(field=prefix, old=a, new=b, category="representation",
                                                             reason="JSON numeric formatting only; equal numeric value")]
    if (type(a) in (int, float) and type(b) in (int, float)
            and math.isclose(a, b, rel_tol=0, abs_tol=1e-12)):
        return [dict(field=prefix, old=a, new=b, category="float-noise",
                     reason="floating-point arithmetic noise (absolute difference <= 1e-12)")]
    reason = ("wire half-tie rounding: exact hue 168.75 rounds to 168.8; old float undershoot gave 168.7 (§3 diagnostic, §4)" if
              scene == "sea" and prefix.endswith("color.hue") and a == 168.7 and b == 168.8 else
              "shared fade horizon clipped at next stop/hold/turn of either lamp (§4.2)" if prefix.endswith("transition") else
              "continuous degree offset and rounded positioned hard boundaries (§3, §4.3)" if scene in ("party", "disco", "nikolaus", "christmas", "halloween", "austria") else
              "segment-aware target stops at the shared boundary (§4.2)")
    return [dict(field=prefix, old=a, new=b, category="substantive", reason=reason)]


def counts(groups):
    """Count substantive changes; split their complement without double counting."""
    categories = [{ch["category"] for ch in group} for group in groups]
    changed = sum("substantive" in cs for cs in categories)
    return dict(changed=changed, unchanged=len(categories)-changed,
                identical=sum(not cs for cs in categories),
                representation_only=sum(cs == {"representation"} for cs in categories),
                float_noise_only=sum("float-noise" in cs and "substantive" not in cs for cs in categories))


class Clock:
    now = 0

    def time(self):
        return 1800000000 + self.now

    def monotonic(self):
        return self.now


def first_pairs(f, pid, v2):
    clock = Clock()
    calls = []

    def publish(topic, payload, **kw):
        calls.append((clock.now, topic, json.loads(payload)))
        return SimpleNamespace(rc=0, is_published=lambda: True)

    with tempfile.TemporaryDirectory() as directory:
        c = f.Controller(SimpleNamespace(publish=publish), directory, clock)
        c.connection(True)
        c.configure(dict(program=pid, round=24, offset=180, brightness=37, duration=0))
        c.start()
        c.tick()
        if f.PROGRAM_BY_ID[pid]["kind"] != "still":
            clock.now = c.next_step
            c.tick()
        return [dict(at=at, lamp=topic.rsplit("/", 2)[-2], payload=value) for at, topic, value in calls]


def scheduler_cases(f, v2):
    """Capture the formerly rational-time assertions and the authored v2 times."""
    rows={}
    with tempfile.TemporaryDirectory() as directory:
        def controller(settings):
            clock=Clock();calls=[]
            def publish(topic,payload,**kw):
                calls.append(json.loads(payload))
                return SimpleNamespace(rc=0,is_published=lambda:True)
            c=f.Controller(SimpleNamespace(publish=publish),directory,clock)
            c._save=lambda:None
            c.connection(True);c.configure(settings);c.start()
            return c,clock,calls

        def observe(c,clock,calls,when,changes=None):
            clock.now=when
            if changes is not None:c.configure(changes)
            before=len(calls);c.tick()
            return dict(at=when,phase=c.phase,next_step=c.next_step,handed=calls[before:],total_handoffs=len(calls))

        c,clock,calls=controller(dict(program="party",offset=90))
        rows["party-delayed-ticks"]=[observe(c,clock,calls,t) for t in (0,8.2,16.3,24.1,40.4,48.2)]
        c,clock,calls=controller(dict(program="party",round=12))
        rows["party-near-boundary"]=[observe(c,clock,calls,0),observe(c,clock,calls,1.7,dict(offset=180))]
        rows["party-near-boundary"] += [observe(c,clock,calls,t) for t in (2,2.0004,2.7104)]
        c,clock,calls=controller(dict(program="party",round=48))
        rows["party-full-second"]=[observe(c,clock,calls,0),observe(c,clock,calls,.5,dict(offset=90))]
        rows["party-full-second"] += [observe(c,clock,calls,t) for t in (1,8.0016)]
        for period in (8,12,48,300):
            c,clock,calls=controller(dict(program="party",round=period,duration=0))
            rows[f"party-original-rational-{period}"]=[observe(c,clock,calls,k*period/6) for k in range(120)]
            c,clock,calls=controller(dict(program="party",round=period,duration=0))
            positions=(0,.1667,.3333,.5,.6667,.8333)
            rows[f"party-authored-decimal-{period}"]=[observe(c,clock,calls,(k//6+positions[k%6])*period) for k in range(120)]
        c,clock,calls=controller(dict(program="party",round=8,duration=0))
        observe(c,clock,calls,0)
        rows["party-rapid-settings-authored"] = []
        for slot in range(1,25):
            positions=(0,.1667,.3333,.5,.6667,.8333)
            previous=((slot-1)//6+positions[(slot-1)%6])*8 if v2 else (slot-1)*8/6
            boundary=(slot//6+positions[slot%6])*8 if v2 else slot*8/6
            for fraction in range(1,100):
                observe(c,clock,calls,previous+(boundary-previous)*fraction/100,
                        dict(brightness=5+fraction%96,offset=180))
            rows["party-rapid-settings-authored"].append(observe(c,clock,calls,boundary))
        c,clock,calls=controller(dict(program="rainbow"))
        rows["smooth-rapid-settings-floor"]=[observe(c,clock,calls,0)]
        for k in range(500):
            value=observe(c,clock,calls,(k+1)*.01,dict(brightness=5+k%96))
            if value["handed"]:rows["smooth-rapid-settings-floor"].append(value)
    return rows


def main():
    old = module("capture_old", "tests/fakes/v1_1/farbspiel.py")
    new = module("capture_new", "service/farbspiel.py")
    baseline = json.loads((ROOT / "tests/fixtures/payloads-v1_1.json").read_text())
    captures, summaries = [], {}

    def capture(section, settings, phase, previous=None):
        scene = settings["program"]
        original = dict(old.DEFAULTS, **settings)
        effective = new.selected_settings(scene, **{k: v for k, v in original.items() if k != "program"})
        effective["end"] = "default" if effective["end"] == "warm" else effective["end"]
        before = previous if previous is not None else old.step_payloads(original, phase)
        after = new.step_payloads(effective, phase)
        row = dict(section=section, settings=effective, phase=phase, old=before, new=after)
        row["changes"] = fields(before, after, scene=scene)
        captures.append(row)
        return row

    for row in baseline["cases"]:
        capture("legacy-756", row["settings"], row["phase"], row["payloads"])
    for pid in ("rainbow", "sunset", "sea", "party"):
        group = [r for r in captures if r["settings"]["program"] == pid]
        pairs = counts([r["changes"] for r in group])
        lamps = counts([fields(r["old"][lamp], r["new"][lamp], scene=pid) for r in group for lamp in ("up", "down")])
        summaries[pid] = dict(pairs=len(group), old_sha256=digest([r["old"] for r in group]),
                              new_sha256=digest([r["new"] for r in group]),
                              changed_pairs=pairs["changed"], unchanged_pairs=pairs["unchanged"],
                              changed_lamps=lamps["changed"], unchanged_lamps=lamps["unchanged"],
                              pair_classification=pairs, lamp_classification=lamps)
    for pid, offset, phase in itertools.product(("rainbow", "sunset", "sea", "party"), (0,90,180), (0,.125,.25,.5,.75,.99)):
        capture("both-lamps-all-offsets", dict(program=pid, round=24, offset=offset), phase)
    for pid, offset in itertools.product(("nikolaus","krampus","carnival"), (0,90,180)):
        capture("three-four-eight-stops", dict(program=pid,offset=offset), 0)
    for pid, phase in (("rainbow",.8749),("sunset",.0747)):
        capture("wrap-rounding",dict(program=pid,round=8),phase)
    capture("party-explicit-offset",dict(program="party",round=24,offset=90),1/12)
    capture("rainbow-clipped-wrap",dict(program="rainbow",round=24),.99)
    all_scenes = {}
    for pid in old.PROGRAM_BY_ID:
        a, b = first_pairs(old,pid,False), first_pairs(new,pid,True)
        lamps = counts([fields(x["payload"], y["payload"], scene=pid) for x,y in zip(a,b)])
        pairs = counts([fields(a[i:i+2], b[i:i+2], scene=pid) for i in range(0,len(a),2)])
        all_scenes[pid] = dict(old=a,new=b,changed_pairs=pairs["changed"],unchanged_pairs=pairs["unchanged"],
                              changed_lamps=lamps["changed"],unchanged_lamps=lamps["unchanged"],
                              pair_classification=pairs,lamp_classification=lamps,
                              changes=[dict(index=i,changes=diff) for i,(x,y) in enumerate(zip(a,b))
                                       if (diff := fields(x,y,scene=pid))])
    old_schedules,new_schedules=scheduler_cases(old,False),scheduler_cases(new,True)
    schedules={name:dict(old=a,new=new_schedules[name],changes=fields(a,new_schedules[name],scene="party" if name.startswith("party") else "rainbow"),
                         observation_classification=counts([fields(x,y) for x,y in zip(a,new_schedules[name])]))
               for name,a in old_schedules.items()}
    rounding = [dict(program=p["id"], stop=k, rational=f"{k}/{len(p['colours'])}",
                     old=k/len(p["colours"]), new=new.PROGRAM_BY_ID[p["id"]]["colours"][k]["position"])
                for p in old.PROGRAMS if p["kind"]=="steps" for k in range(len(p["colours"]))
                if k/len(p["colours"]) != new.PROGRAM_BY_ID[p["id"]]["colours"][k]["position"]]
    result = dict(provenance=dict(original="96825eb43",refactor="892e41c3b",base="175c5b6",
                                 v2="3dec335 + uncommitted r3 corrections; patch SHA256 in builder report",
                                 v2_source_sha256={path:hashlib.sha256((ROOT/path).read_bytes()).hexdigest()
                                                   for path in ("service/farbspiel.py", "service/farbspiel-page.html", "scripts/capture-v2-goldens.py")},
                                 command="python3 -B scripts/capture-v2-goldens.py"),
                  summaries=summaries, cases=captures, first_two_steps=all_scenes, rounded_positions=rounding,
                  scheduler_cases=schedules)
    (ROOT/"tests/fixtures/payloads-v2.json").write_text(json.dumps(result,indent=2,ensure_ascii=True)+"\n")
    lines=["# V2 wire capture diff", "", "Generated offline with `python3 -B scripts/capture-v2-goldens.py`.",
           "Old source: `96825eb43`; refactor: `892e41c3b`; capture base: `175c5b6`.",
           "V2 source: commit `3dec335` plus the uncommitted r3 corrections; the builder report binds the delivered patch SHA256. Exact source-file SHA256 values are in the manifest provenance.",
           "", "The immutable v1.1 pin is test evidence only. Production has one v2 engine.",
           "The full machine-readable manifest, including every unchanged case, is [payloads-v2.json](../tests/fixtures/payloads-v2.json).",
           "The original input product and old serialized payloads remain in [payloads-v1_1.json](../tests/fixtures/payloads-v1_1.json).",
           "",
           "R2 normalizes hue endpoints before rounding the forward difference to four decimals and resolving 180° ties positively. Blend weights within 1e-9 of an endpoint preserve its exact colour form, including CT. Decimal ties, reverse/ping-pong CT hold ends, captured sent status and a two-round scheduler sweep are pinned in [test_farbspiel.py](../tests/test_farbspiel.py).",
           "R3 snaps stop/hold boundaries in phase space before ping-pong folding can double scheduler rounding error. The sweep covers all CT-stop built-ins at softness 1/2/5/10/25/50/100, offsets 0/45/90/180/240/359, loop/ping-pong and forward/reverse, with rounds 24/60 (still scenes send once).",
           "", "| Scene | Pairs | Changed / unchanged pairs | Changed / unchanged lamps | Old SHA256 | V2 SHA256 |",
           "| --- | --- | --- | --- | --- | --- |"]
    for pid,s in summaries.items():
        lines.append(f"| {pid} | {s['pairs']} | {s['changed_pairs']} / {s['unchanged_pairs']} | {s['changed_lamps']} / {s['unchanged_lamps']} | `{s['old_sha256']}` | `{s['new_sha256']}` |")
    lines += ["", "There are 189 pairs per scene, 756 total. Changed counts include only substantive differences.",
              "Equal numeric values with different JSON formatting and arithmetic noise (absolute difference <= 1e-12, no relative tolerance) count as unchanged. Every field difference is retained below with its category and reason.",
              "Unchanged cases are the exhaustive complement of cases with substantive differences in each named section.",
              "", "| Scene | Identical pairs | Formatting-only pairs | Float-noise-only pairs (may also include formatting) |",
              "| --- | --- | --- | --- |"]
    for pid,s in summaries.items():
        c=s["pair_classification"]
        lines.append(f"| {pid} | {c['identical']} | {c['representation_only']} | {c['float_noise_only']} |")
    lines += [
              "", "## Positioned-stop rounding", "", "| Scene | Stop | Old k/N | V2 |", "| --- | --- | --- | --- |"]
    for r in rounding:
        lines.append(f"| {r['program']} | {r['stop']} | {r['rational']} = {r['old']} | {r['new']} |")
    lines += ["", "## Exhaustive payload differences", "", "Each case records scene, round, offset, brightness, phase and every differing lamp field. Formatting and noise entries do not count as substantive changes.", ""]
    for i,r in enumerate(captures):
        if not r["changes"]:
            continue
        s=r["settings"]
        lines += [f"- Case {i}, {r['section']}: {s['program']}, round {s['round']}, offset {s['offset']}, brightness {s['brightness']}, phase {r['phase']}:"]
        for ch in r["changes"]:
            lines.append(f"  - `{ch['field']}`: `{json.dumps(ch['old'])}` → `{json.dumps(ch['new'])}`; {ch['category']}: {ch['reason']}.")
    lines += ["", "## All 31 scenes: first two actual batches", "",
              "These capture complete wire payloads and event times; still scenes send once. The second moving batch is evaluated at the scheduler deadline, rather than assuming nominal status.interval is the next deadline.", ""]
    for pid,r in all_scenes.items():
        lines.append(f"- {pid}: changed/unchanged pairs {r['changed_pairs']}/{r['unchanged_pairs']}; changed/unchanged wire lamps {r['changed_lamps']}/{r['unchanged_lamps']} (pair comparison includes deadline changes).")
        c=r["pair_classification"]
        lines.append(f"  Unchanged pair breakdown: {c['identical']} identical, {c['representation_only']} formatting only, {c['float_noise_only']} float noise (may include formatting).")
        if not r["changes"]:
            lines.append(f"- {pid}: unchanged.")
        for item in r["changes"]:
            for ch in item["changes"]:
                reason = 'next event of either lamp and rounded positions (§4.3)' if ch['field']=='at' and ch['category']=='substantive' else ch['reason']
                lines.append(f"- {pid}, handoff {item['index']}, `{ch['field']}`: `{json.dumps(ch['old'])}` → `{json.dumps(ch['new'])}`; {ch['category']}: {reason}.")
    lines += ["", "## Scheduler assertion changes", "",
              "The fixed products above cover both-lamp offsets, 3/4/8-stop offsets and wrap-rounding assertions. Party's extra u=1/12, offset 90 vector pins lower 35° → 120° with unchanged upper 0°; rainbow u=.99, round 24 pins 11.4° / 1 s → 0° / .24 s.",
              "Party tests now advance to the rounded authored event positions, including shifted lower events, rather than exact rational k/N times. A 90° offset may introduce an event halfway through an upper segment. Rapid settings continue to defer an extra batch that would leave less than a full second before the next event. Tests retain the batch floor, cancellation and receipt assertions.",
              "Baseline names, colours/order (except four-stop rainbow expansion), tempo, brightness and seasons are compared against the immutable source data. R4 rounding shifts are listed above; no additional aesthetic changes are intended."]
    lines += ["", "## Exhaustive scheduler comparison", "",
              "Each indexed observation has its full old/new clock, phase, next deadline and wire handoffs in the machine-readable manifest. Both original rational inputs and authored decimal event inputs are retained. The rapid authored comparison uses each version's authored boundary times; other products use the same observation times.", ""]
    for name,row in schedules.items():
        changes=row["changes"]
        c=row["observation_classification"]
        lines.append(f"- {name}: {len(row['old'])} observations; {c['changed']} changed, {c['unchanged']} unchanged (exhaustive complement); unchanged breakdown: {c['identical']} identical, {c['representation_only']} formatting only, {c['float_noise_only']} float noise (may include formatting).")
        for ch in changes:
            reason=ch["reason"] if ch["category"]!="substantive" else "rounded positions and next event of either lamp; extra batches defer to preserve the one-second floor (§4.3)" if name.startswith("party") else "shared segment horizon with the unchanged one-second floor (§4.2)"
            lines.append(f"  - `{ch['field']}`: `{json.dumps(ch['old'])}` → `{json.dumps(ch['new'])}`; {ch['category']}: {reason}.")
    (ROOT/"docs/goldens-v2-diff.md").write_text("\n".join(lines)+"\n")


if __name__ == "__main__":
    main()
