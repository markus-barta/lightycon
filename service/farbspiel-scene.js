// OPS-814: the dining-room pendant over its table, lit by two colours.
//
// No page or service knowledge in here. The caller decides what the lamps show:
//
//   const scene = createLampScene(container, options);   // throws without WebGL
//   scene.set({ up: { rgb: [r, g, b], level }, down: { rgb: [r, g, b], level } });
//   scene.dispose();
//
// options.reducedMotion: true or false fixes it; left out, the scene follows the viewer's
// prefers-reduced-motion setting, also when it changes later.
//
// rgb is sRGB, 0..1 per channel; level is 0 (off) to 1. Nothing is drawn unless
// something changed, so an idle scene costs no CPU and no GPU time.
import * as THREE from "three";

const CEILING = 2.5;
const BAR = { y: 1.52, length: 1.3, height: 0.034, depth: 0.05 };
const TABLE = { y: 0.74, width: 2.1, depth: 0.95 };
const VIEW = { radius: 4.7, target: [0, 1.3, 0], azimuth: 0.32, polar: 1.4 };
const LIMIT = { azimuth: 0.85, polarMin: 1.14, polarMax: 1.6 };
const FADE_MS = 800;
const SPOTS = [-0.44, 0, 0.44];
const unit = (x) => Math.min(1, Math.max(0, x));

function plankTexture() {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 512;
  const g = canvas.getContext("2d");
  const rows = 8;
  const h = canvas.height / rows;
  // A fixed sequence instead of Math.random: the floor looks the same on every visit.
  let seed = 7;
  const next = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  for (let row = 0; row < rows; row++) {
    const shift = next() * 512;
    for (const x of [shift - 512, shift, shift + 512]) {
      const tone = 0.86 + 0.14 * next();
      g.fillStyle = `rgb(${Math.round(176 * tone)},${Math.round(138 * tone)},${Math.round(100 * tone)})`;
      g.fillRect(x, row * h, 512, h);
      g.fillStyle = "rgba(40,24,12,0.55)";
      g.fillRect(x, row * h, 2, h);
    }
    g.fillStyle = "rgba(40,24,12,0.5)";
    g.fillRect(0, row * h, 512, 2);
  }
  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace;
  texture.wrapS = texture.wrapT = THREE.RepeatWrapping;
  texture.repeat.set(2, 5);
  texture.anisotropy = 4;
  return texture;
}

function haloMaterial() {
  return new THREE.ShaderMaterial({
    transparent: true,
    depthWrite: false,
    toneMapped: false,
    blending: THREE.AdditiveBlending,
    uniforms: {
      up: { value: new THREE.Color(0, 0, 0) },
      down: { value: new THREE.Color(0, 0, 0) },
      reach: { value: BAR.length / 2 },
    },
    vertexShader: `
      varying vec2 at;
      void main() {
        at = position.xy;
        gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
      }`,
    fragmentShader: `
      varying vec2 at;
      uniform vec3 up;
      uniform vec3 down;
      uniform float reach;
      void main() {
        vec2 d = vec2(max(abs(at.x) - reach, 0.0), at.y);
        float r = length(d);
        float glow = 0.6 * exp(-r * 24.0) + 0.15 * exp(-r * 6.5);
        float edge = 1.0 - smoothstep(0.05, 0.5, r);
        float seam = 0.015 + 0.8 * r;
        vec3 colour = mix(down, up, smoothstep(-seam, seam, at.y));
        gl_FragColor = vec4(colour * glow * edge, 1.0);
        #include <colorspace_fragment>
      }`,
  });
}

function buildRoom(scene, own) {
  const keep = (thing) => {
    own.push(thing);
    return thing;
  };
  const mat = (color, roughness, extra) =>
    keep(
      new THREE.MeshStandardMaterial({
        color,
        roughness,
        metalness: 0,
        ...extra,
      }),
    );
  const box = (w, h, d) => keep(new THREE.BoxGeometry(w, h, d));
  const put = (geometry, material, x, y, z, parent = scene) => {
    const mesh = new THREE.Mesh(geometry, material);
    mesh.position.set(x, y, z);
    mesh.castShadow = true;
    mesh.receiveShadow = true;
    parent.add(mesh);
    return mesh;
  };

  const wall = mat("#d6cfc4", 0.95);
  const floorMap = keep(plankTexture());
  const floor = put(
    keep(new THREE.PlaneGeometry(9, 8)),
    mat("#ffffff", 0.6, { map: floorMap }),
    0,
    0,
    0.6,
  );
  floor.rotation.x = -Math.PI / 2;
  const ceiling = put(
    keep(new THREE.PlaneGeometry(9, 8)),
    mat("#f2efe9", 0.95),
    0,
    CEILING,
    0.6,
  );
  ceiling.rotation.x = Math.PI / 2;
  put(keep(new THREE.PlaneGeometry(9, CEILING)), wall, 0, CEILING / 2, -1.75);
  const side = put(
    keep(new THREE.PlaneGeometry(8, CEILING)),
    wall,
    -3.3,
    CEILING / 2,
    0.6,
  );
  side.rotation.y = Math.PI / 2;
  const right = put(
    keep(new THREE.PlaneGeometry(8, CEILING)),
    wall,
    3.3,
    CEILING / 2,
    0.6,
  );
  right.rotation.y = -Math.PI / 2;
  put(box(9, 0.08, 0.02), mat("#e6e1d8", 0.8), 0, 0.04, -1.74);

  const board = mat("#c9b394", 0.7);
  put(box(1.9, 0.42, 0.34), board, -0.2, 0.31, -1.56);
  const vase = keep(new THREE.CylinderGeometry(0.06, 0.085, 0.26, 28));
  put(vase, mat("#e9e4da", 0.5), -0.92, 0.65, -1.56);

  const oak = mat("#b07f50", 0.55);
  put(box(TABLE.width, 0.04, TABLE.depth), oak, 0, TABLE.y - 0.02, 0);
  const leg = box(0.07, TABLE.y - 0.04, 0.07);
  for (const x of [-1, 1])
    for (const z of [-1, 1])
      put(
        leg,
        oak,
        x * (TABLE.width / 2 - 0.1),
        (TABLE.y - 0.04) / 2,
        z * (TABLE.depth / 2 - 0.1),
      );

  const seat = box(0.43, 0.035, 0.42);
  const back = box(0.43, 0.3, 0.025);
  const foot = box(0.032, 0.45, 0.032);
  const post = box(0.032, 0.42, 0.028);
  const ash = mat("#8f8577", 0.7);
  for (const [x, z, turn] of [
    [-0.62, -0.66, Math.PI],
    [0, -0.66, Math.PI],
    [0.62, -0.66, Math.PI],
    [-1.28, 0, -Math.PI / 2],
    [1.28, 0, Math.PI / 2],
  ]) {
    const chair = new THREE.Group();
    put(seat, ash, 0, 0.45, 0, chair);
    put(back, ash, 0, 0.79, 0.2, chair);
    for (const fx of [-0.19, 0.19]) {
      put(post, ash, fx, 0.66, 0.2, chair);
      for (const fz of [-0.18, 0.19]) put(foot, ash, fx, 0.225, fz, chair);
    }
    chair.position.set(x, 0, z);
    chair.rotation.y = turn;
    scene.add(chair);
  }
  // A bench on the near side keeps the table in view.
  put(box(1.5, 0.04, 0.3), ash, 0, 0.44, 0.68);
  for (const x of [-0.66, 0.66]) put(box(0.04, 0.42, 0.28), ash, x, 0.21, 0.68);

  const ceramic = mat("#f1ede6", 0.35);
  const profile = [
    [0.001, 0],
    [0.07, 0.004],
    [0.13, 0.045],
    [0.16, 0.09],
    [0.152, 0.09],
    [0.12, 0.045],
    [0.06, 0.016],
    [0.001, 0.014],
  ];
  const bowl = keep(
    new THREE.LatheGeometry(
      profile.map(([x, y]) => new THREE.Vector2(x, y)),
      40,
    ),
  );
  put(bowl, ceramic, 0.02, TABLE.y, 0.02);
  const fruit = keep(new THREE.SphereGeometry(0.047, 24, 16));
  const skin = mat("#e9d7b0", 0.6);
  for (const [x, y, z] of [
    [-0.04, 0.07, 0.02],
    [0.06, 0.07, 0.05],
    [0.03, 0.075, -0.05],
    [0.02, 0.125, 0.01],
  ])
    put(fruit, skin, 0.02 + x, TABLE.y + y, 0.02 + z);
  const plate = keep(new THREE.CylinderGeometry(0.13, 0.1, 0.014, 40));
  const cup = keep(new THREE.CylinderGeometry(0.036, 0.03, 0.1, 24));
  for (const z of [-0.29, 0.29])
    for (const x of [-0.62, 0.62]) {
      put(plate, ceramic, x, TABLE.y + 0.007, z);
      put(cup, ceramic, x + 0.2, TABLE.y + 0.05, z - Math.sign(z) * 0.08);
    }

  const metal = mat("#20262a", 0.45);
  const bar = put(box(BAR.length, BAR.height, BAR.depth), metal, 0, BAR.y, 0);
  bar.castShadow = false;
  const wire = keep(
    new THREE.CylinderGeometry(0.004, 0.004, CEILING - BAR.y, 8),
  );
  for (const x of [-0.42, 0.42])
    put(wire, metal, x, (CEILING + BAR.y) / 2, 0).castShadow = false;
  put(
    box(0.98, 0.025, 0.07),
    mat("#eceae5", 0.8),
    0,
    CEILING - 0.0125,
    0,
  ).castShadow = false;

  const strip = keep(
    new THREE.PlaneGeometry(BAR.length - 0.03, BAR.depth - 0.012),
  );
  const strips = {};
  for (const [name, sign] of [
    ["up", 1],
    ["down", -1],
  ]) {
    const material = keep(
      new THREE.MeshBasicMaterial({ color: 0, toneMapped: false }),
    );
    const mesh = new THREE.Mesh(strip, material);
    mesh.position.set(0, BAR.y + sign * (BAR.height / 2 + 0.001), 0);
    mesh.rotation.x = (-sign * Math.PI) / 2;
    scene.add(mesh);
    // The strips lie flat; a thin lip on the long sides makes them visible from the table.
    const lip = keep(
      new THREE.BoxGeometry(BAR.length - 0.01, 0.011, BAR.depth + 0.004),
    );
    const lipMesh = new THREE.Mesh(lip, material);
    lipMesh.position.set(0, BAR.y + sign * (BAR.height / 2 - 0.005), 0);
    scene.add(lipMesh);
    strips[name] = material;
  }
  return strips;
}

export function createLampScene(container, options = {}) {
  // Every resource adds its own way out, so a failure halfway leaves nothing behind.
  const undo = [];
  const dispose = () => {
    while (undo.length) undo.pop()();
  };
  try {
    return start(container, options, undo, dispose);
  } catch (error) {
    dispose();
    throw error;
  }
}

function start(container, options, undo, dispose) {
  const {
    reducedMotion,
    allowSoftware = false,
    label = "",
    onLost = null,
  } = options;
  const canvas = document.createElement("canvas");
  // Asked here, not by three: a missing context is an answer, not a console error.
  const context = canvas.getContext("webgl2", {
    alpha: true,
    antialias: true,
    depth: true,
    stencil: false,
    premultipliedAlpha: true,
    powerPreference: "low-power",
    failIfMajorPerformanceCaveat: !allowSoftware,
  });
  if (!context) throw new Error("no WebGL");
  const renderer = new THREE.WebGLRenderer({
    canvas,
    context,
    antialias: true,
  });
  undo.push(() => {
    renderer.dispose();
    if (!context.isContextLost()) renderer.forceContextLoss();
  });
  renderer.toneMapping = THREE.NeutralToneMapping;
  renderer.toneMappingExposure = 1.15;
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  renderer.shadowMap.autoUpdate = false;
  renderer.shadowMap.needsUpdate = true;
  canvas.style.cssText =
    "position:absolute;inset:0;width:100%;height:100%;display:block;touch-action:pan-y;cursor:grab";
  if (label) {
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", label);
  } else canvas.setAttribute("aria-hidden", "true");

  const scene = new THREE.Scene();
  scene.background = new THREE.Color("#05090b");
  const camera = new THREE.PerspectiveCamera(34, 4 / 3, 0.5, 20);
  const own = [];
  undo.push(() => own.forEach((thing) => thing.dispose()));
  const strips = buildRoom(scene, own);
  const halo = haloMaterial();
  const haloShape = new THREE.PlaneGeometry(BAR.length + 1.04, 1.04);
  own.push(halo, haloShape);
  const haloMesh = new THREE.Mesh(haloShape, halo);
  haloMesh.position.set(0, BAR.y, 0);
  haloMesh.renderOrder = 2;
  scene.add(haloMesh);

  // The room stays readable while the lamp is off: a little cool light from the side.
  scene.add(new THREE.HemisphereLight("#9db2bf", "#5a5048", 0.42));
  const dusk = new THREE.DirectionalLight("#a9c1d2", 0.5);
  dusk.position.set(3, 2.4, 3);
  scene.add(dusk);
  const bounce = new THREE.HemisphereLight(0, 0, 1);
  scene.add(bounce);

  const lamps = { up: [], down: [] };
  for (const x of SPOTS) {
    const up = new THREE.SpotLight(0, 0, 0, 1.46, 1, 2);
    up.position.set(x, BAR.y + 0.03, 0);
    up.target.position.set(x, CEILING, 0);
    const down = new THREE.SpotLight(0, 0, 0, 1.22, 1, 2);
    down.position.set(x, BAR.y - 0.03, 0);
    down.target.position.set(x, 0, 0);
    own.push(down);
    down.castShadow = true;
    down.shadow.mapSize.set(1024, 1024);
    down.shadow.camera.near = 0.1;
    down.shadow.camera.far = 4;
    down.shadow.radius = 5;
    down.shadow.bias = -0.0006;
    down.shadow.normalBias = 0.012;
    scene.add(up, up.target, down, down.target);
    lamps.up.push(up);
    lamps.down.push(down);
  }

  const state = {
    up: {
      colour: new THREE.Color(0, 0, 0),
      target: 0,
      level: 0,
      from: 0,
      at: 0,
    },
    down: {
      colour: new THREE.Color(0, 0, 0),
      target: 0,
      level: 0,
      from: 0,
      at: 0,
    },
  };
  const view = { azimuth: VIEW.azimuth, polar: VIEW.polar };
  const target = new THREE.Vector3(...VIEW.target);
  const scratch = new THREE.Color();
  let frame = 0;
  let dead = false;
  undo.push(() => {
    dead = true;
    cancelAnimationFrame(frame);
  });

  function place() {
    camera.position
      .setFromSphericalCoords(VIEW.radius, view.polar, view.azimuth)
      .add(target);
    camera.lookAt(target);
    // The halo turns around the bar's long axis only and stays just behind the bar.
    const tilt = Math.atan2(camera.position.y - BAR.y, camera.position.z);
    haloMesh.rotation.x = -tilt;
    haloMesh.position.set(
      0,
      BAR.y - 0.045 * Math.sin(tilt),
      -0.045 * Math.cos(tilt),
    );
  }
  // The level is a function of time, so a fade keeps its pace while no frames are drawn
  // (hidden tab) and a new target starts from where the fade really is.
  // With reduced motion a fade is over at once, and stays over when the setting changes.
  function settle(lamp, now) {
    lamp.from = lamp.target;
    lamp.at = now - FADE_MS;
  }
  function progress(lamp, now) {
    return Math.min(1, Math.max(0, (now - lamp.at) / FADE_MS));
  }
  function levelAt(lamp, now) {
    if (still()) settle(lamp, now);
    const part = progress(lamp, now);
    return lamp.from + (lamp.target - lamp.from) * (1 - Math.pow(1 - part, 3));
  }
  function apply(now) {
    let moving = false;
    for (const name of ["up", "down"]) {
      const lamp = state[name];
      lamp.level = levelAt(lamp, now);
      if (progress(lamp, now) < 1) moving = true;
      const strong = name === "up" ? 3.6 : 6.4;
      for (const light of lamps[name]) {
        light.color.copy(lamp.colour);
        light.intensity = strong * lamp.level;
      }
      strips[name].color.copy(lamp.colour).multiplyScalar(lamp.level);
      halo.uniforms[name].value.copy(lamp.colour).multiplyScalar(lamp.level);
    }
    // Light that came back from the ceiling and from the table.
    bounce.color.copy(state.up.colour).multiplyScalar(0.62 * state.up.level);
    bounce.color.add(
      scratch.copy(state.down.colour).multiplyScalar(0.1 * state.down.level),
    );
    bounce.groundColor
      .copy(state.down.colour)
      .multiplyScalar(0.13 * state.down.level);
    return moving;
  }
  function draw(now) {
    frame = 0;
    if (dead) return;
    if (renderer.getPixelRatio() !== ratio()) resize();
    const moving = apply(now);
    renderer.render(scene, camera);
    if (moving) ask();
  }
  function ask() {
    if (!frame && !dead) frame = requestAnimationFrame(draw);
  }
  const ratio = () => Math.min(window.devicePixelRatio || 1, 2);
  function resize() {
    const w = container.clientWidth;
    const h = container.clientHeight;
    if (!w || !h || dead) return;
    renderer.setPixelRatio(ratio());
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    ask();
  }
  function set(next) {
    if (dead) return;
    let changed = false;
    for (const name of ["up", "down"]) {
      const lamp = state[name];
      const wanted = next[name];
      if (!wanted || ![...wanted.rgb, wanted.level].every(Number.isFinite))
        continue;
      scratch.setRGB(...wanted.rgb.map(unit), THREE.SRGBColorSpace);
      if (!scratch.equals(lamp.colour)) {
        lamp.colour.copy(scratch);
        changed = true;
      }
      const level = unit(wanted.level);
      if (level !== lamp.target) {
        const now = performance.now();
        lamp.from = levelAt(lamp, now);
        lamp.target = level;
        lamp.at = now;
        if (still()) settle(lamp, now);
        changed = true;
      }
    }
    if (changed) ask();
  }

  let grip = null;
  const down = (event) => {
    if (!event.isPrimary || event.button !== 0) return;
    grip = {
      id: event.pointerId,
      x: event.clientX,
      y: event.clientY,
      azimuth: view.azimuth,
      polar: view.polar,
    };
    canvas.setPointerCapture(event.pointerId);
    canvas.style.cursor = "grabbing";
  };
  const move = (event) => {
    if (!grip || event.pointerId !== grip.id) return;
    const scale = 2.4 / Math.max(1, container.clientWidth);
    const azimuth = grip.azimuth - (event.clientX - grip.x) * scale;
    const polar = grip.polar - (event.clientY - grip.y) * scale * 0.7;
    view.azimuth = Math.min(LIMIT.azimuth, Math.max(-LIMIT.azimuth, azimuth));
    view.polar = Math.min(LIMIT.polarMax, Math.max(LIMIT.polarMin, polar));
    place();
    ask();
  };
  const end = (event) => {
    if (!grip || event.pointerId !== grip.id) return;
    grip = null;
    canvas.style.cursor = "grab";
  };
  const home = () => {
    view.azimuth = VIEW.azimuth;
    view.polar = VIEW.polar;
    place();
    ask();
  };
  const lost = (event) => {
    event.preventDefault();
    dispose();
    if (onLost) onLost();
  };
  const events = {
    pointerdown: down,
    pointermove: move,
    pointerup: end,
    pointercancel: end,
    dblclick: home,
    webglcontextlost: lost,
  };
  for (const [name, handler] of Object.entries(events)) {
    canvas.addEventListener(name, handler);
    undo.push(() => canvas.removeEventListener(name, handler));
  }
  const observer = new ResizeObserver(resize);
  undo.push(() => observer.disconnect());

  // Another screen can change the pixel density without changing the size in CSS pixels.
  let density = null;
  const watch = () => {
    if (density) density.removeEventListener("change", moved);
    density = window.matchMedia(
      `(resolution: ${window.devicePixelRatio || 1}dppx)`,
    );
    density.addEventListener("change", moved);
  };
  function moved() {
    watch();
    resize();
  }
  undo.push(() => density?.removeEventListener("change", moved));
  watch();

  const motion =
    typeof reducedMotion === "boolean"
      ? null
      : window.matchMedia("(prefers-reduced-motion: reduce)");
  const still = () => (motion ? motion.matches : reducedMotion);
  // A changed setting takes effect with the next frame; a running fade then ends at once.
  const motionChanged = () => {
    if (still())
      for (const lamp of Object.values(state)) settle(lamp, performance.now());
    ask();
  };
  if (motion) {
    motion.addEventListener("change", motionChanged);
    undo.push(() => motion.removeEventListener("change", motionChanged));
  }

  place();
  undo.push(() => canvas.remove());
  container.append(canvas);
  observer.observe(container);
  resize();
  return { set, resize, home, dispose, canvas };
}
