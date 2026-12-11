/* A measured grid floor under the 3D model viewer (viewer.html).
 *
 * <model-viewer> has no floor of its own: shadow-intensity draws a soft shadow
 * on an invisible ground and the model otherwise floats on the panel's light
 * grey.  This script gives it one, built from the model's own dimensions so
 * the cells are real units.
 *
 * The floor is a second, declarative <extra-model> rather than a replacement
 * renderer: it loads into the same scene, the ground shadow falls on it, and
 * the component frames both when asked.  Adding one re-loads the whole scene
 * and fires 'load' again; that second event is the only signal that the grid
 * is in the scene.
 *
 * The geometry is built here, in metres, instead of shipped in static/: the
 * cell size depends on the model, and baking it into the vertices keeps the
 * line width a constant fraction of a cell.  The grid is a nicety, so the
 * whole thing sits in one try/catch: a model that cannot be measured, or a
 * scene that refuses the extra model, still shows exactly as it did before.
 */
(function () {
  "use strict";

  // The square's side, as a multiple of the model's footprint.
  var SQUARE_SIDE = 1.5;
  // Of a cell.  Thin enough to read as a line at any size.
  var LINE_WIDTH = 0.04;

  var viewer = document.querySelector("model-viewer");
  var label = document.querySelector(".vgrid");
  if (!viewer || !label) return;

  // idle → loading (the extra-model has been appended) → done (the grid
  // loaded, or failed, and the page is left alone from then on).
  var phase = "idle";
  var extra = null;
  var extraUrl = null;
  var labelText = "";

  function decimal(value) {
    if (value >= 1) return String(Math.round(value));
    var places = Math.min(6, Math.ceil(-Math.log10(value)));
    return value.toFixed(places);
  }

  function gridLabel(cell) {
    if (cell < 0.01) return "Grid " + decimal(cell * 1000) + " mm";
    if (cell < 1) return "Grid " + decimal(cell * 100) + " cm";
    return "Grid " + decimal(cell) + " m";
  }

  /* Two triangles per line, flat on the floor.  GL lines would be one pixel
   * wide at every distance, so the lines are quads whose width is a fraction
   * of the cell.  The two directions are lifted apart by a quarter of that
   * width: coplanar quads would z-fight into a shimmer at every crossing. */
  function gridPositions(cell, cells, centre, floor) {
    var side = cells * cell;
    var left = centre.x - side / 2;
    var right = centre.x + side / 2;
    var back = centre.z - side / 2;
    var front = centre.z + side / 2;
    var half = (cell * LINE_WIDTH) / 2;
    var lift = half / 4;

    var positions = [];
    var indices = [];

    function quad(minX, minZ, maxX, maxZ, height) {
      var first = positions.length / 3;
      positions.push(
        minX, height, minZ,
        maxX, height, minZ,
        maxX, height, maxZ,
        minX, height, maxZ
      );
      indices.push(first, first + 1, first + 2, first, first + 2, first + 3);
    }

    for (var index = 0; index <= cells; index += 1) {
      var along = left + index * cell;
      var across = back + index * cell;
      quad(along - half, back, along + half, front, floor);
      quad(left, across - half, right, across + half, floor + lift);
    }

    return {positions: positions, indices: indices};
  }

  function glbFile(gltf, binary) {
    var json = new TextEncoder().encode(JSON.stringify(gltf));
    var jsonPadding = (4 - (json.length % 4)) % 4;
    var binaryPadding = (4 - (binary.length % 4)) % 4;
    var total =
      12 + 8 + json.length + jsonPadding + 8 + binary.length + binaryPadding;
    var file = new Uint8Array(new ArrayBuffer(total));
    var view = new DataView(file.buffer);

    view.setUint32(0, 0x46546c67, true); // "glTF"
    view.setUint32(4, 2, true);
    view.setUint32(8, total, true);

    var offset = 12;
    view.setUint32(offset, json.length + jsonPadding, true);
    view.setUint32(offset + 4, 0x4e4f534a, true); // "JSON"
    offset += 8;
    file.set(json, offset);
    file.fill(0x20, offset + json.length, offset + json.length + jsonPadding);
    offset += json.length + jsonPadding;

    view.setUint32(offset, binary.length + binaryPadding, true);
    view.setUint32(offset + 4, 0x004e4942, true); // "BIN\0"
    offset += 8;
    file.set(binary, offset);

    return new Blob([file], {type: "model/gltf-binary"});
  }

  function gridGlb(cell, cells, centre, floor) {
    var geometry = gridPositions(cell, cells, centre, floor);
    var positions = geometry.positions;
    var indices = geometry.indices;
    var positionData = new Float32Array(positions);
    var indexData = new Uint16Array(indices);
    var binary = new Uint8Array(
      positionData.byteLength + indexData.byteLength
    );
    binary.set(new Uint8Array(positionData.buffer), 0);
    binary.set(new Uint8Array(indexData.buffer), positionData.byteLength);

    var low = [Infinity, Infinity, Infinity];
    var high = [-Infinity, -Infinity, -Infinity];
    for (var index = 0; index < positions.length; index += 3) {
      for (var axis = 0; axis < 3; axis += 1) {
        low[axis] = Math.min(low[axis], positions[index + axis]);
        high[axis] = Math.max(high[axis], positions[index + axis]);
      }
    }

    var gltf = {
      asset: {version: "2.0"},
      scene: 0,
      scenes: [{nodes: [0]}],
      nodes: [{mesh: 0}],
      meshes: [
        {primitives: [{attributes: {POSITION: 0}, indices: 1, material: 0}]}
      ],
      materials: [
        {
          pbrMetallicRoughness: {
            // Linear values; the rendered grey sits between the model's own
            // tones and the panel's #d9d9e6 ground.
            baseColorFactor: [0.45, 0.45, 0.55, 1],
            metallicFactor: 0,
            roughnessFactor: 1
          },
          doubleSided: true,
          extensions: {KHR_materials_unlit: {}}
        }
      ],
      extensionsUsed: ["KHR_materials_unlit"],
      buffers: [{byteLength: binary.length}],
      bufferViews: [
        {
          buffer: 0,
          byteOffset: 0,
          byteLength: positionData.byteLength,
          target: 34962
        },
        {
          buffer: 0,
          byteOffset: positionData.byteLength,
          byteLength: indexData.byteLength,
          target: 34963
        }
      ],
      accessors: [
        {
          bufferView: 0,
          componentType: 5126,
          count: positions.length / 3,
          type: "VEC3",
          min: low,
          max: high
        },
        {
          bufferView: 1,
          componentType: 5123,
          count: indices.length,
          type: "SCALAR"
        }
      ]
    };

    return glbFile(gltf, binary);
  }

  function addGrid() {
    var dimensions = viewer.getDimensions();
    var centre = viewer.getBoundingBoxCenter();
    var footprint = Math.max(dimensions.x, dimensions.z);
    if (!(footprint > 0) || !isFinite(footprint)) return false;

    // The smallest power of ten that is at least a twentieth of the
    // footprint, so the model covers 2 to 20 cells and the square holds at
    // most about 30.  Rounding to the nearest power of ten instead allowed up
    // to about 47 cells, and on a phone that many lines read as noise.  A
    // power of ten keeps the label round (1 mm, 1 cm, 10 cm, 1 m).
    var exponent = Math.ceil(Math.log10(footprint / 20));
    // Below a micrometre the cells are past anything the label can express
    // usefully, so such a model is left without a grid.
    if (exponent < -6) return false;
    var cell = Math.pow(10, exponent);
    var cells = Math.max(1, Math.ceil((footprint * SQUARE_SIDE) / cell));
    var floor = centre.y - dimensions.y / 2;

    extra = document.createElement("extra-model");
    extraUrl = URL.createObjectURL(gridGlb(cell, cells, centre, floor));
    extra.setAttribute("src", extraUrl);
    viewer.appendChild(extra);
    labelText = gridLabel(cell);
    return true;
  }

  function onLoad() {
    try {
      if (phase === "idle") {
        phase = "loading";
        if (!addGrid()) phase = "done";
        return;
      }
      if (phase !== "loading") return;
      // The original model's load has already been handled, so this one is
      // the re-load the extra-model started: both are in the scene now, and
      // framing again brings the grid into the camera.  Only now does the
      // label make a promise about what is on screen.
      phase = "done";
      label.textContent = " \u00b7 " + labelText;
      label.hidden = false;
      viewer.updateFraming();
    } catch (error) {
      // No grid and no label: the page is still a working viewer.
      phase = "done";
    }
  }

  function onError() {
    if (phase !== "loading") return;
    phase = "done";
    // The component clears the scene for the failed pair, so the original
    // model is only still there if the extra is taken back out.  Removing it
    // makes the component load the original on its own again; the grid is
    // never retried and its label stays hidden.
    extra.remove();
    URL.revokeObjectURL(extraUrl);
  }

  viewer.addEventListener("load", onLoad);
  viewer.addEventListener("error", onError);
})();
