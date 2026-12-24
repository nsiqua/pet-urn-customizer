import * as T from "three";
import { OrbitControls } from "./OrbitControls.js";

const vector = (...args) => new T.Vector3(...args);
const material = new T.MeshStandardMaterial({ color: 0xeeeeee, roughness: 0.72, side: T.DoubleSide });

function plate() {
  const group = new T.Group();
  const bed = new T.Mesh(
    new T.BoxGeometry(256, 256, 4),
    new T.MeshStandardMaterial({ color: 0x454548, roughness: 0.85 }),
  );
  bed.position.z = -2.12;
  bed.receiveShadow = true;
  const grid = new T.GridHelper(256, 32, 0x878787, 0x666669);
  grid.rotation.x = Math.PI / 2;
  grid.position.z = -0.06;
  group.add(bed, grid);
  return group;
}

function mesh(vertices, indices) {
  const geometry = new T.BufferGeometry();
  geometry.setAttribute("position", new T.BufferAttribute(vertices, 3));
  if (indices) geometry.setIndex(new T.BufferAttribute(indices, 1));
  geometry.computeVertexNormals();
  const part = new T.Mesh(geometry, material);
  part.castShadow = true;
  part.receiveShadow = !indices;
  if (indices) {
    part.material = material.clone();
    part.material.side = T.FrontSide;
    part.material.shadowSide = T.FrontSide;
  }
  return part;
}

export function createViewer(canvas) {
  const renderer = new T.WebGLRenderer({ canvas, alpha: true, antialias: true });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = T.PCFSoftShadowMap;
  const scene = new T.Scene();
  const camera = new T.PerspectiveCamera(28, 1, 0.2, 4000);
  camera.up.set(0, 0, 1);
  camera.position.set(0, -350, 100);
  const controls = new OrbitControls(camera, canvas);
  controls.minDistance = 8;
  controls.maxDistance = 2200;
  controls.screenSpacePanning = true;
  const key = new T.DirectionalLight(0xfffaf4, 1.65);
  key.position.set(-220, -170, 340);
  key.castShadow = true;
  key.shadow.mapSize.set(1024, 1024);
  key.shadow.normalBias = 0.13;
  key.shadow.bias = -0.00015;
  key.shadow.radius = 3;
  const rim = new T.DirectionalLight(0xe5edff, 1.8);
  rim.position.set(90, 180, 180);
  const ambient = new T.HemisphereLight(0xffffff, 0xcac3c0, 1.16);
  ambient.position.set(0, 0, 1);
  const texture = document.createElement("canvas");
  texture.width = texture.height = 256;
  const ctx = texture.getContext("2d");
  const shade = ctx.createRadialGradient(128, 128, 0, 128, 128, 128);
  shade.addColorStop(0, "#000b");
  shade.addColorStop(0.53, "#0008");
  shade.addColorStop(1, "#0000");
  ctx.fillStyle = shade;
  ctx.fillRect(0, 0, 256, 256);
  const floor = new T.Mesh(
    new T.PlaneGeometry(1, 1),
    new T.MeshBasicMaterial({ map: new T.CanvasTexture(texture), transparent: true, depthWrite: false }),
  );
  floor.receiveShadow = true;
  floor.position.z = -0.1;
  const urn = new T.Group(),
    bed = plate(),
    second = bed.clone();
  scene.add(urn, bed, second, floor, key, key.target, rim, ambient);
  let base,
    body,
    lid,
    meta,
    printing = false,
    view = "reset",
    frame;
  function draw() {
    if (!frame)
      frame = requestAnimationFrame(() => {
        frame = 0;
        renderer.render(scene, camera);
      });
  }
  controls.addEventListener("change", draw);
  controls.addEventListener("start", () => {
    view = "manual";
    highlight();
  });
  function highlight() {
    for (const button of document.querySelectorAll("[data-view]"))
      button.setAttribute("aria-pressed", button.dataset.view === view);
  }
  function place() {
    if (!meta) return;
    const { layout, center, sizing, lidHeight } = meta;
    const split = layout.plate_count === 2;
    const offset = split ? 264 : 128;
    bed.visible = lid.visible = printing;
    second.visible = printing && split;
    floor.visible = !printing;
    floor.scale.setScalar(180 * sizing.scale);
    bed.position.x = 128 - offset;
    second.position.x = 400 - offset;
    const [x, y] = layout.urn_xy;
    const scale = sizing.scale;
    urn.scale.setScalar(scale);
    urn.position.set(
      printing ? x - offset - center[0] * scale : 0,
      printing ? y - 128 - center[1] * scale : 0,
      0,
    );
    lid.scale.setScalar(scale);
    lid.position.set(layout.lid_xy[0] - offset, layout.lid_xy[1] - 128, lidHeight / 2);
    const extent = printing && split ? 340 : Math.max(110, meta.size[2], printing ? 200 : 0);
    Object.assign(key.shadow.camera, {
      left: -extent,
      right: extent,
      top: extent,
      bottom: -extent,
      far: 950,
    });
    key.shadow.camera.updateProjectionMatrix();
    draw();
  }
  function focus(next) {
    view = next;
    highlight();
    if (!meta || view === "manual") return;
    const [w, d, h] = meta.size;
    const baseOnly = !body;
    const split = meta.layout.plate_count === 2;
    let target = urn.position.clone().add(vector(0, 0, h * 0.47));
    let direction = vector(0.33, -1, baseOnly ? 0.51 : 0.2);
    let width = Math.max(w, d) * 1.16,
      height = baseOnly ? d * 0.65 : h * 1.1;
    if (printing && view !== "engraving") {
      target = vector(0, 0, h * 0.23);
      direction = vector(0, -1, 0.92);
      width = split ? 551 : 280;
      height = 177 + h * 0.35;
    }
    if (view === "front" || view === "side") {
      direction = view === "front" ? vector(0, -1, 0.001) : vector(1, 0, 0.001);
      if (printing) {
        target.z = h * 0.47;
        height = h * 1.12;
        if (view === "side") width = 280;
      }
    }
    if (view === "top") {
      direction = vector(0, -0.0001, 1);
      height = printing ? 276 : d * 1.2;
    }
    if (view === "engraving") {
      target = urn.position.clone().add(vector(0, -47 * meta.sizing.scale, meta.baseHeight / 2));
      direction = vector(0, -1, 0.015);
      width = 99 * meta.sizing.scale;
      height = meta.baseHeight * 2;
    }
    const usable = Math.max(0.47, Math.min(0.77, 1 - 180 / canvas.clientHeight));
    const fit = Math.max(height / usable, width / (camera.aspect * 0.88));
    const distance =
      fit / (2 * Math.tan(T.MathUtils.degToRad(camera.fov / 2))) +
      (view === "engraving" ? 0 : printing ? 50 : d * 0.2);
    controls.target.copy(target);
    camera.position.copy(target).addScaledVector(direction.normalize(), distance);
    controls.update();
    draw();
  }
  new ResizeObserver(() => {
    const { clientWidth: w, clientHeight: h } = canvas;
    if (!w || !h) return;
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    focus(view);
    draw();
  }).observe(canvas);
  function remove(part) {
    if (part) {
      part.removeFromParent();
      part.geometry.dispose();
      if (part.material !== material) part.material.dispose();
    }
  }
  return {
    focus,
    setPrint(value) {
      printing = value;
      place();
      focus("reset");
    },
    clear() {
      remove(body);
      remove(base);
      remove(lid);
      body = base = lid = meta = null;
      urn.visible = bed.visible = second.visible = false;
      view = "reset";
      draw();
    },
    update(info, buffer) {
      let offset = 0;
      const [foot, vertices, indices, cover] = info.lengths.map((length, i) => {
        const Type = i === 2 ? Uint32Array : Float32Array;
        const data = new Type(buffer, offset, length);
        offset += length * 4;
        return data;
      });
      if (offset !== buffer.byteLength) throw Error("Incomplete preview. Please retry.");
      remove(base);
      remove(lid);
      base = mesh(foot);
      urn.add(base);
      if (vertices.length) {
        remove(body);
        body = mesh(vertices, indices);
        urn.add(body);
      }
      lid = mesh(cover);
      scene.add(lid);
      urn.visible = true;
      meta = info;
      place();
      focus(view);
    },
    resizeModel(scale) {
      if (!meta) return;
      urn.scale.setScalar(scale);
      lid.scale.setScalar(scale);
      draw();
    },
  };
}
