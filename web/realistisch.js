// Ansicht "Realistisch": dieselben Bahnen wie in der Ansicht "Körper", aber mit three.js gezeichnet - Material mit Glanz
// und Rauheit, Licht aus der Umgebung, weiche Schatten, sichtbare Schichtrillen, ein Druckbett mit Oberfläche.
//
// Die Datei wird erst geladen, wenn jemand die Ansicht wählt; ohne sie arbeitet die Seite wie bisher. Sie baut keine
// eigene Geometrie: Bahnkörper, Fortschritt je Ecke, Kamera, Düsenposition und Bedienung kommen aus dem Viewer in
// index.html. Gezeichnet wird auf eine eigene Fläche, die über der bisherigen liegt und keine Mausereignisse annimmt -
// drehen, schieben und zoomen laufen weiter über die Fläche darunter.
import * as THREE from "./three.module.min.js";

const HOT_COLOUR = new THREE.Vector3(1.0, 0.16, 0.03);

// Umgebung, die sich im Material spiegelt: ein dunkler Raum mit hellen Flächen an der Decke und an zwei Seiten, wie eine
// Werkbank unter Lampen. Z zeigt nach oben, wie im Rest der Ansicht.
function buildEnvironment(renderer) {
  const room = new THREE.Scene();
  const wall = new THREE.Mesh(new THREE.BoxGeometry(40, 40, 40), new THREE.MeshBasicMaterial({ color: 0x30343a, side: THREE.BackSide }));
  room.add(wall);
  const addPanel = (x, y, z, width, height, brightness, facing) => {
    const panel = new THREE.Mesh(new THREE.PlaneGeometry(width, height), new THREE.MeshBasicMaterial({ color: new THREE.Color(brightness, brightness, brightness * 0.97), side: THREE.DoubleSide }));
    panel.position.set(x, y, z); panel.lookAt(facing[0], facing[1], facing[2]); room.add(panel); };
  addPanel(0, 0, 19, 16, 16, 9, [0, 0, 0]);           // Decke
  addPanel(-19, -6, 6, 14, 10, 5, [0, 0, 4]);         // Fenster links
  addPanel(8, 19, 4, 12, 8, 3, [0, 0, 4]);            // helle Wand hinten
  addPanel(0, 0, -19, 30, 30, 0.35, [0, 0, 0]);       // Boden: wenig Licht von unten
  const generator = new THREE.PMREMGenerator(renderer), environment = generator.fromScene(room, 0.03).texture;
  generator.dispose(); wall.geometry.dispose();
  return environment;
}

// Oberfläche der Druckplatte: feines Korn wie bei einer strukturierten PEI-Platte (als Höhenbild) und ein blasses
// Raster alle 10 mm (als Farbbild).
function buildBedTextures(bedWidth, bedDepth) {
  const grain = document.createElement("canvas"); grain.width = grain.height = 256;
  const grainContext = grain.getContext("2d"), grainImage = grainContext.createImageData(256, 256);
  let seed = 12345; const random = () => { seed = (seed * 1664525 + 1013904223) >>> 0; return seed / 4294967296; };
  for (let i = 0; i < 256 * 256; i++) { const value = 110 + Math.floor(random() * 110); grainImage.data.set([value, value, value, 255], i * 4); }
  grainContext.putImageData(grainImage, 0, 0);
  const grainTexture = new THREE.CanvasTexture(grain); grainTexture.wrapS = grainTexture.wrapT = THREE.RepeatWrapping; grainTexture.repeat.set(bedWidth / 14, bedDepth / 14);
  const pixelsPerMillimetre = Math.min(8, 2048 / Math.max(bedWidth, bedDepth)), lines = document.createElement("canvas");
  lines.width = Math.round(bedWidth * pixelsPerMillimetre); lines.height = Math.round(bedDepth * pixelsPerMillimetre);
  const context = lines.getContext("2d"); context.fillStyle = "#26282b"; context.fillRect(0, 0, lines.width, lines.height);
  context.strokeStyle = "rgba(255,255,255,0.07)"; context.lineWidth = 1;
  for (let x = 0; x <= bedWidth; x += 10) { context.beginPath(); context.moveTo(Math.round(x * pixelsPerMillimetre) + 0.5, 0); context.lineTo(Math.round(x * pixelsPerMillimetre) + 0.5, lines.height); context.stroke(); }
  for (let y = 0; y <= bedDepth; y += 10) { context.beginPath(); context.moveTo(0, Math.round(y * pixelsPerMillimetre) + 0.5); context.lineTo(lines.width, Math.round(y * pixelsPerMillimetre) + 0.5); context.stroke(); }
  const lineTexture = new THREE.CanvasTexture(lines); lineTexture.colorSpace = THREE.SRGBColorSpace; lineTexture.anisotropy = 8;
  return { grainTexture, lineTexture };
}

// Düse in echter Größe, Spitze im Ursprung, Achse nach oben: Spitze, Kegel, Bund, Sechskant, Schaft
function buildNozzle() {
  const nozzle = new THREE.Group();
  const steel = new THREE.MeshStandardMaterial({ color: 0x8a8d91, metalness: 1.0, roughness: 0.32 });
  const turned = profile => { const geometry = new THREE.LatheGeometry(profile.map(([radius, height]) => new THREE.Vector2(radius, height)), 40); geometry.rotateX(Math.PI / 2); return geometry; };
  const body = new THREE.Mesh(turned([[0, 0], [0.5, 0], [3.0, 2.6], [3.0, 3.4]]), steel);
  const shaft = new THREE.Mesh(turned([[3.0, 7.4], [3.0, 13.0], [0, 13.0]]), steel);
  const hexGeometry = new THREE.CylinderGeometry(4.04, 4.04, 4.0, 6); hexGeometry.rotateX(Math.PI / 2); hexGeometry.translate(0, 0, 5.4);
  const hex = new THREE.Mesh(hexGeometry, steel);
  const strandGeometry = new THREE.CylinderGeometry(0.875, 0.875, 28, 20); strandGeometry.rotateX(Math.PI / 2); strandGeometry.translate(0, 0, 27);
  const strand = new THREE.Mesh(strandGeometry, new THREE.MeshStandardMaterial({ color: 0x10994a, roughness: 0.42, metalness: 0 }));
  for (const mesh of [body, shaft, hex, strand]) { mesh.castShadow = true; mesh.receiveShadow = true; nozzle.add(mesh); }
  return { nozzle, strand };
}

export class RealisticView {
  constructor(viewer) {
    this.viewer = viewer;
    const canvas = this.canvas = document.createElement("canvas"); canvas.className = "realCanvas"; canvas.setAttribute("aria-hidden", "true");
    viewer.canvas.insertAdjacentElement("afterend", canvas);
    const renderer = this.renderer = new THREE.WebGLRenderer({ canvas, antialias: true, powerPreference: "high-performance" });
    renderer.outputColorSpace = THREE.SRGBColorSpace; renderer.toneMapping = THREE.NeutralToneMapping; renderer.toneMappingExposure = 1.0;      // hält die Filamentfarben, statt helle Flächen auszubleichen
    renderer.shadowMap.enabled = true; renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    const scene = this.scene = new THREE.Scene(); scene.background = new THREE.Color(0x0c0e11);
    scene.environment = buildEnvironment(renderer); scene.environmentIntensity = 0.38;
    this.camera = new THREE.PerspectiveCamera(35, 1, 1, 1000); this.camera.up.set(0, 0, 1);
    // Hauptlicht aus derselben Richtung wie in der Ansicht "Körper"; es wirft den Schatten
    const sun = this.sun = new THREE.DirectionalLight(0xfff4e6, 1.7); sun.castShadow = true; sun.shadow.mapSize.set(4096, 4096);
    scene.add(sun); scene.add(sun.target);
    scene.add(new THREE.HemisphereLight(0xdfe8f5, 0x1a1c20, 0.22));
    this.moving = new THREE.Group(); scene.add(this.moving);        // Bett und Teil: fahren zusammen nach unten, die Düse bleibt auf ihrer Höhe
    const { nozzle, strand } = buildNozzle(); this.nozzle = nozzle; this.strand = strand; nozzle.visible = false; scene.add(nozzle);
    // gemeinsame Werte fuer das Material der Bahnen und fuer seinen Schattenwurf
    this.shared = { uProgress: { value: 0 }, uGlowSpan: { value: 0 }, uPalette: { value: Array.from({ length: 16 }, () => new THREE.Vector3(0.1, 0.6, 0.3)) }, uHot: { value: HOT_COLOUR }, uPixelsPerMillimetreAtOne: { value: 1000 } };
    this.partMaterial = this.buildPartMaterial(); this.partDepthMaterial = this.buildPartDepthMaterial();
  }
  // Material der Bahnen: gewöhnliches Kunststoff-Material von three.js, an drei Stellen ergänzt.
  //  1. Farbe je Filament aus der Farbtabelle (wie in der Ansicht "Körper").
  //  2. Nur zeichnen, was schon gedruckt ist (Fortschrittswert je Ecke gegen den Stand des Drucks).
  //  3. Querschnitt einer echten Bahn: Die Geometrie ist ein kantiger Strang; die Rundung kommt aus der Beleuchtung.
  //     "profile" trägt je Ecke die Richtung quer zur Bahn (xy, Länge = Lage zwischen Mitte und Kante) und ob die Ecke
  //     oben (1) oder unten (0) liegt. An der Flanke dreht sich die Flächenrichtung von schräg unten nach schräg oben -
  //     das ergibt die Rillen zwischen den Schichten -, auf der Oberseite ist sie eben und kippt erst zur Kante hin.
  buildPartMaterial() {
    const material = new THREE.MeshStandardMaterial({ color: 0xffffff, roughness: 0.58, metalness: 0.0, side: THREE.DoubleSide, shadowSide: THREE.DoubleSide });      // beide Seiten: Die Dreiecke der Bahnkörper haben keine einheitliche Umlaufrichtung
    material.onBeforeCompile = shader => { Object.assign(shader.uniforms, this.shared);
      shader.vertexShader = shader.vertexShader
        .replace("#include <common>", "#include <common>\nattribute float progress; attribute float filament; attribute vec3 profile; uniform vec3 uPalette[16]; varying float vProgress; varying vec3 vProfile; varying vec3 vFilamentColour;")
        .replace("#include <begin_vertex>", "#include <begin_vertex>\nvProgress = progress; vProfile = profile; vFilamentColour = uPalette[int(filament + 0.5)];");
      shader.fragmentShader = shader.fragmentShader
        .replace("#include <common>", "#include <common>\nuniform float uProgress, uGlowSpan, uPixelsPerMillimetreAtOne; uniform vec3 uHot; varying float vProgress; varying vec3 vProfile; varying vec3 vFilamentColour;")
        .replace("#include <clipping_planes_fragment>", "#include <clipping_planes_fragment>\nif (vProgress >= uProgress) discard;")
        .replace("#include <color_fragment>", "#include <color_fragment>\ndiffuseColor.rgb = vFilamentColour;")
        .replace("#include <normal_fragment_begin>", `
          float across = length(vProfile.xy); vec2 crossDirection = across > 0.0001 ? vProfile.xy / across : vec2(0.0);
          float upShare = clamp(vProfile.z, 0.0, 1.0);
          // Nah: Oberseite eben, nur das äußere Sechstel kippt zur Kante; die Flanke dreht von schräg unten nach schräg
          // oben, das ergibt die Rillen zwischen den Schichten. tilt = Winkel der Flächenrichtung über der Waagerechten.
          // Wie viele Bildpunkte eine 0,2 mm hohe Bahn an genau dieser Stelle einnimmt, aus ihrem eigenen Abstand zur Kamera.
          // (Bis 21.12.2026 galt für das ganze Bild der Abstand zum Blickpunkt. Der wandert beim Zoomen auf den
          // Mauszeiger, also flimmerten weiter hinten liegende Flächen je nach Weg, auf dem man hingezoomt hatte.)
          float strandPixels = 0.2 * uPixelsPerMillimetreAtOne / max(vViewPosition.z, 0.001);
          float detail = clamp((strandPixels - 2.0) / 3.0, 0.0, 1.0);
          float tilt = upShare > 0.999 ? 1.5708 - smoothstep(0.84, 1.0, across) * 0.55 : (2.0 * upShare - 1.0) * 0.62;
          vec3 nearNormal = vec3(crossDirection * cos(tilt), sin(tilt));
          // Fern: Eine Bahn ist schmaler als ein Bildpunkt. Helle Oberseite neben dunkler Flanke ergäbe dann Wellenmuster
          // (Moiré), am stärksten an schrägen Flächen, wo jede Schicht eine kleine Stufe zeigt. Deshalb dort ein weiches
          // Profil ohne Sprung: Flanke und Kante der Oberseite gleich gerichtet, zur Bahnmitte sanft nach oben gedreht.
          vec3 farNormal = normalize(vec3(crossDirection * across * 0.9, 0.62 + 0.38 * (1.0 - across) * upShare));
          vec3 strandNormal = normalize(mix(farNormal, nearNormal, detail));
          vec3 normal = normalize((viewMatrix * vec4(strandNormal, 0.0)).xyz);
          vec3 nonPerturbedNormal = normal;`)
        .replace("#include <emissivemap_fragment>", `#include <emissivemap_fragment>
          float heat = uGlowSpan > 0.0 ? clamp(1.0 - (uProgress - vProgress) / uGlowSpan, 0.0, 1.0) : 0.0; heat = heat * heat * (3.0 - 2.0 * heat);
          diffuseColor.rgb *= 1.0 - 0.7 * heat; totalEmissiveRadiance += uHot * heat * 1.9;`); };
    return material;
  }
  buildPartDepthMaterial() {
    const material = new THREE.MeshDepthMaterial({ depthPacking: THREE.RGBADepthPacking, side: THREE.DoubleSide });
    material.onBeforeCompile = shader => { shader.uniforms.uProgress = this.shared.uProgress;
      shader.vertexShader = shader.vertexShader.replace("#include <common>", "#include <common>\nattribute float progress; varying float vProgress;").replace("#include <begin_vertex>", "#include <begin_vertex>\nvProgress = progress;");
      shader.fragmentShader = shader.fragmentShader.replace("#include <common>", "#include <common>\nuniform float uProgress; varying float vProgress;").replace("#include <clipping_planes_fragment>", "#include <clipping_planes_fragment>\nif (vProgress >= uProgress) discard;"); };
    return material;
  }
  // Bahnkörper aus den Feldern des Viewers übernehmen (ohne sie zu kopieren)
  adoptGeometry(viewer) {
    const arrays = viewer.solidArrays;
    if (this.part) { this.moving.remove(this.part); this.part.geometry.dispose(); this.part = null; }
    if (this.bed) { this.moving.remove(this.bed); this.bed.geometry.dispose(); this.bed.material.map.dispose(); this.bed.material.bumpMap.dispose(); this.bed.material.dispose(); this.bed = null; }
    this.adoptedArrays = arrays; this.adoptedProgress = null;
    if (!arrays) return;
    const geometry = new THREE.BufferGeometry(), interleaved = new THREE.InterleavedBuffer(arrays.geometry, 6);
    geometry.setAttribute("position", new THREE.InterleavedBufferAttribute(interleaved, 3, 0));
    geometry.setAttribute("profile", new THREE.InterleavedBufferAttribute(interleaved, 3, 3));
    geometry.setAttribute("filament", new THREE.BufferAttribute(arrays.cornerFilaments, 1));
    geometry.setIndex(new THREE.BufferAttribute(arrays.indices, 1));
    // Die Dreiecke stehen in Druckreihenfolge. firstIndexOfSection[n] = Stelle im Index-Feld, ab der Querschnitt n vorkommt:
    // Damit wird nur gezeichnet, was schon gedruckt sein kann, statt bei jedem Bild alle Dreiecke zu verwerfen.
    const sectionCount = arrays.geometry.length / 30, firstIndexOfSection = new Uint32Array(sectionCount + 1); let nextSection = 0;
    for (let i = 0; i < arrays.indices.length && nextSection < sectionCount; i++) { const section = Math.floor(arrays.indices[i] / 5); while (nextSection <= section) firstIndexOfSection[nextSection++] = i - (i % 3); }
    while (nextSection <= sectionCount) firstIndexOfSection[nextSection++] = arrays.indices.length;
    this.firstIndexOfSection = firstIndexOfSection; this.sectionCount = sectionCount;
    const [minX, minY, maxX, maxY] = viewer.model.bbox, height = viewer.model.height || 1;
    geometry.boundingSphere = new THREE.Sphere(new THREE.Vector3((minX + maxX) / 2, (minY + maxY) / 2, height / 2), Math.hypot(maxX - minX, maxY - minY, height) / 2 + 5);
    const part = this.part = new THREE.Mesh(geometry, this.partMaterial); part.customDepthMaterial = this.partDepthMaterial;
    part.castShadow = true; part.receiveShadow = true; part.frustumCulled = false; this.moving.add(part);
    // Druckplatte: 3 mm dick, Oberseite knapp unter den Bahnen der ersten Schicht
    const [bedMinX, bedMinY, bedMaxX, bedMaxY] = viewer.groundRect, bedWidth = bedMaxX - bedMinX, bedDepth = bedMaxY - bedMinY;
    const { grainTexture, lineTexture } = buildBedTextures(bedWidth, bedDepth);
    const bed = this.bed = new THREE.Mesh(new THREE.BoxGeometry(bedWidth, bedDepth, 3), new THREE.MeshStandardMaterial({ map: lineTexture, bumpMap: grainTexture, bumpScale: 0.6, roughness: 0.82, metalness: 0.15 }));
    bed.position.set((bedMinX + bedMaxX) / 2, (bedMinY + bedMaxY) / 2, -1.5 - 0.03); bed.receiveShadow = true; this.moving.add(bed);
  }
  // viewer.draw() ruft das statt der eigenen Zeichnung auf. frame: Kamera und Bettversatz, wie der Viewer sie gerechnet hat.
  render(viewer, frame) {
    if (viewer.solidArrays !== this.adoptedArrays) this.adoptGeometry(viewer);
    if (!this.part) return false;
    if (viewer.solidCornerProgress !== this.adoptedProgress) {       // Zeiten nachgeregelt: Fortschrittswerte je Ecke erneuern
      this.adoptedProgress = viewer.solidCornerProgress; this.part.geometry.setAttribute("progress", new THREE.BufferAttribute(this.adoptedProgress, 1)); }
    const canvas = this.canvas, renderer = this.renderer; let pixelRatio = Math.min(window.devicePixelRatio || 1, 2);
    const width = viewer.canvas.clientWidth, height = viewer.canvas.clientHeight; if (!width || !height) return false;
    // Aus der Ferne das Bild feiner rechnen, als es gezeigt wird; der Browser verkleinert es wieder und glättet dabei
    // Maßstab: Bildpunkte je Millimeter in einem Millimeter Abstand, und daraus die Feinheit an der fernsten Stelle des Teils
    const displayedHeight = height * pixelRatio, pixelsPerMillimetreAtOne = displayedHeight / (2 * Math.tan(viewer.fieldOfView / 2));
    const farthest = Math.hypot(frame.eyePosition[0] - viewer.homeCenter[0], frame.eyePosition[1] - viewer.homeCenter[1], frame.eyePosition[2] - viewer.homeCenter[2] - frame.bedOffsetZ) + viewer.radius;
    const detailAtFarthest = Math.max(0, Math.min(1, (0.2 * pixelsPerMillimetreAtOne / farthest - 2) / 3));
    this.shared.uPixelsPerMillimetreAtOne.value = pixelsPerMillimetreAtOne;
    if (detailAtFarthest < 0.6) pixelRatio = Math.round(pixelRatio * Math.min(2, 4096 / Math.max(width * pixelRatio, height * pixelRatio, 1)) * 4) / 4;
    // genau über die bisherige Fläche legen (sie wechselt Ort und Größe, wenn Kamerabild und Ansicht getauscht werden)
    const base = viewer.canvas, placement = [base.offsetLeft, base.offsetTop, width, height, pixelRatio].join();
    if (this.placement !== placement) { this.placement = placement; const baseStyle = getComputedStyle(base);
      Object.assign(canvas.style, { left: base.offsetLeft + "px", top: base.offsetTop + "px", width: width + "px", height: height + "px", zIndex: baseStyle.zIndex, borderRadius: baseStyle.borderRadius });
      renderer.setPixelRatio(pixelRatio); renderer.setSize(width, height, false); }
    const camera = this.camera; camera.fov = viewer.fieldOfView * 180 / Math.PI; camera.aspect = width / height; camera.near = frame.near; camera.far = frame.far;
    camera.position.set(...frame.eyePosition); camera.lookAt(...viewer.center); camera.updateProjectionMatrix();
    // Farben: Tabelle des Viewers (dort für den dunklen Grund etwas angehoben) zurück auf die echte Farbe, dann in den
    // Farbraum, in dem das Licht gerechnet wird
    const palette = this.shared.uPalette.value, colour = this._colour || (this._colour = new THREE.Color());
    for (let i = 0; i < 16; i++) { colour.setRGB(...[0, 1, 2].map(channel => Math.max(0.015, (viewer.palette[i * 3 + channel] - 0.09) / 0.91)), THREE.SRGBColorSpace); palette[i].set(colour.r, colour.g, colour.b); }
    const progress = viewer.estimatedProgress; this.shared.uProgress.value = progress; this.shared.uGlowSpan.value = frame.glowSpan;
    // nur den Teil des Index-Felds zeichnen, der schon gedruckt sein kann (erster Querschnitt jenseits des Stands, per Halbierung)
    const cornerProgress = this.adoptedProgress; let low = 0, high = this.sectionCount;
    while (low < high) { const middle = (low + high) >> 1; if (cornerProgress[middle * 5] < progress) low = middle + 1; else high = middle; }
    this.part.geometry.setDrawRange(0, this.firstIndexOfSection[Math.min(this.sectionCount, low + 12)]);
    this.moving.position.z = frame.bedOffsetZ;
    if (viewer.nozzlePosition) { this.nozzle.visible = true; this.nozzle.position.set(viewer.nozzlePosition[0], viewer.nozzlePosition[1], viewer.nozzlePosition[2] + frame.bedOffsetZ);
      const strandColour = palette[viewer.filamentAtProgress(progress)]; this.strand.material.color.setRGB(strandColour.x, strandColour.y, strandColour.z); }
    else this.nozzle.visible = false;
    // Schatten: Ausschnitt wie in der Ansicht "Körper" - der sichtbare Bereich plus so weit, wie ein Schatten hineinfallen kann
    const radius = viewer.radius, lightDirection = viewer.lightDirection, layers = viewer.layers;
    const printedTopZ = layers[Math.min(layers.length - 1, Math.max(0, Math.floor(progress)))].z || 0;
    const shadowReach = printedTopZ * Math.hypot(lightDirection[0], lightDirection[1]) / lightDirection[2];
    const shadowHalfSize = Math.min(radius * 1.6, Math.max(frame.distance * 0.9, 6) + shadowReach * 1.1 + 2);
    const sun = this.sun, [centerX, centerY, centerZ] = viewer.center;
    sun.position.set(centerX + lightDirection[0] * radius * 3, centerY + lightDirection[1] * radius * 3, centerZ + lightDirection[2] * radius * 3); sun.target.position.set(centerX, centerY, centerZ);
    const shadowCamera = sun.shadow.camera;
    shadowCamera.left = shadowCamera.bottom = -shadowHalfSize; shadowCamera.right = shadowCamera.top = shadowHalfSize; shadowCamera.near = radius * 0.5; shadowCamera.far = radius * 6; shadowCamera.updateProjectionMatrix();
    // Toleranz passend zur Größe eines Bildpunkts der Schattenkarte, sonst wirft eine Fläche Streifen auf sich selbst
    sun.shadow.bias = -Math.max(0.0008, 5.0 * (2 * shadowHalfSize / 4096) / (radius * 5.5)) * (1 + 4 * (1 - detailAtFarthest)); sun.shadow.radius = 3;
    renderer.render(this.scene, camera);
    return true;
  }
  setShown(isShown) { this.canvas.hidden = !isShown; }
}
