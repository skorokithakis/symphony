/* A measured CAD-style grid floor under the 3D model viewer (viewer.html).
 *
 * <model-viewer> has no floor of its own, so the model floats on the panel's
 * light grey.  This script gives it one, built from the model's own
 * dimensions so the cells are real units: a thin line every cell, a heavier
 * one every fifth cell, and a floor that fades out towards its edges instead
 * of ending at a hard border.  There is deliberately no ground shadow; it
 * drew a dark blurred band across the grid, and the grid is the ground now.
 * The lighting is likewise none of this file's business: the page gives the
 * component the committed studio HDR (studio.hdr, from misc/studio-hdr.py),
 * and with no shadow map the component casts no shadow of its own, so the
 * only thing under the model is this floor.
 *
 * The floor is a second, declarative <extra-model> rather than a replacement
 * renderer: it loads into the same scene and the camera deliberately stays
 * framed on the model, so the floor runs out past the frame and fades like a
 * CAD view.  That framing relies on the pinned model-viewer 4.4.0: its
 * baked-shadow heuristic takes a large, flat, transparent mesh for a ground
 * shadow and leaves it out of the scene bounds, so the camera stays on the
 * model.  Do not make the floor opaque, or add anything to the mesh that
 * gives it height, without replacing that exclusion deliberately.  Adding an
 * extra model re-loads the whole scene and fires 'load' again; that second
 * event is the only signal that the grid is in the scene.
 *
 * The geometry is built here, in metres, instead of shipped in static/: the
 * cell size depends on the model, and baking it into the vertices keeps the
 * line width a constant fraction of a cell.  The fade needs per-vertex alpha,
 * so every line is split into per-cell quads with a COLOR_0 attribute, which
 * in turn outgrows 16-bit indices.  The grid is a nicety, so the whole thing
 * sits in one try/catch: a model that cannot be measured, or a scene that
 * refuses the extra model, still shows exactly as it did before.
 */
(function () {
  "use strict";

  // How many footprints across the floor is, before rounding up to whole
  // heavy cells.
  var EXTENT = 7;
  // A heavy line every this many cells.
  var MAJOR_EVERY = 5;
  // Full line widths, as fractions of a cell.
  var MINOR_WIDTH = 0.03;
  var MAJOR_WIDTH = 0.06;
  // Lines keep full alpha out to this fraction of the half-extent, then fade
  // to nothing at the edge.
  var FADE_START = 0.45;
  // Linear RGB.  The lighter minor grey and the darker heavy grey both read
  // on the #d9d9e6 ground.
  var MINOR_COLOUR = [0.6, 0.6, 0.68];
  var MAJOR_COLOUR = [0.45, 0.45, 0.53];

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

  function fade(x, z, centre, half) {
    var radius = Math.max(Math.abs(x - centre.x), Math.abs(z - centre.z)) / half;
    if (radius <= FADE_START) return 1;
    return Math.max(0, (1 - radius) / (1 - FADE_START));
  }

  /* Quads flat on the floor, one pair of triangles per cell of every line.
   * GL lines would be one pixel wide at every distance, so the lines are
   * quads whose width is a fraction of the cell.  Splitting each line per
   * cell is what lets COLOR_0 fade it out towards the edge.  The two tiers
   * and the two directions are set a hair apart, and the whole stack a hair
   * below the floor: coplanar quads would z-fight, and a line above the floor
   * would draw over a model thinner than the lift. */
  function gridGeometry(cell, cells, centre, floor) {
    var side = cells * cell;
    var half = side / 2;
    var left = centre.x - half;
    var back = centre.z - half;
    var minorHalf = (cell * MINOR_WIDTH) / 2;
    var majorHalf = (cell * MAJOR_WIDTH) / 2;
    var lift = minorHalf / 4;
    var sink = cell * 0.001;

    var positions = [];
    var colours = [];
    var indices = [];

    function quad(minX, minZ, maxX, maxZ, height, colour) {
      var first = positions.length / 3;
      var corners = [
        [minX, minZ],
        [maxX, minZ],
        [maxX, maxZ],
        [minX, maxZ],
      ];
      for (var corner = 0; corner < corners.length; corner += 1) {
        var x = corners[corner][0];
        var z = corners[corner][1];
        positions.push(x, height, z);
        colours.push(
          colour[0],
          colour[1],
          colour[2],
          fade(x, z, centre, half)
        );
      }
      indices.push(first, first + 1, first + 2, first, first + 2, first + 3);
    }

    for (var line = 0; line <= cells; line += 1) {
      var major = line % MAJOR_EVERY === 0;
      var halfWidth = major ? majorHalf : minorHalf;
      var colour = major ? MAJOR_COLOUR : MINOR_COLOUR;
      var tier = major ? 2 * lift : 0;
      var lineX = left + line * cell;
      var lineZ = back + line * cell;
      for (var segment = 0; segment < cells; segment += 1) {
        var startX = left + segment * cell;
        var startZ = back + segment * cell;
        // The line at a constant z, varying x.
        quad(
          startX,
          lineZ - halfWidth,
          startX + cell,
          lineZ + halfWidth,
          floor - sink - 3 * lift + tier,
          colour
        );
        // The line at a constant x, varying z, the highest layer.
        quad(
          lineX - halfWidth,
          startZ,
          lineX + halfWidth,
          startZ + cell,
          floor - sink - 2 * lift + tier,
          colour
        );
      }
    }

    return {positions: positions, colours: colours, indices: indices};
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

  // STL files arrive in millimetres with the Z axis up; glTF is in metres
  // with Y up, so every vertex is scaled and rotated before it becomes a
  // GLB.  Stored facet normals are ignored (exporters get them wrong) and a
  // flat normal is computed per triangle instead, with unindexed vertices.
  // Binary is recognised by its exact size, because a binary header may
  // begin with "solid" and an ASCII file never has that byte length.
  var STL_SCALE = 0.001;
  var STL_NUMBER = "[+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:[eE][+-]?\\d+)?";
  var STL_VERTEX =
    "vertex\\s+(" +
    STL_NUMBER +
    ")\\s+(" +
    STL_NUMBER +
    ")\\s+(" +
    STL_NUMBER +
    ")";
  var STL_FACET = new RegExp(
    "facet\\s+normal\\s+" +
      STL_NUMBER +
      "\\s+" +
      STL_NUMBER +
      "\\s+" +
      STL_NUMBER +
      "\\s+outer\\s+loop\\s+" +
      STL_VERTEX +
      "\\s+" +
      STL_VERTEX +
      "\\s+" +
      STL_VERTEX +
      "\\s+endloop\\s+endfacet",
    "gi"
  );

  function isBinaryStl(buffer) {
    if (buffer.byteLength < 84) return false;
    var count = new DataView(buffer).getUint32(80, true);
    return buffer.byteLength === 84 + count * 50;
  }

  function parseBinaryStl(buffer) {
    var view = new DataView(buffer);
    var count = view.getUint32(80, true);
    var raw = new Float64Array(count * 9);
    var offset = 84;
    for (var triangle = 0; triangle < count; triangle += 1) {
      for (var vertex = 0; vertex < 3; vertex += 1) {
        var base = offset + 12 + vertex * 12;
        var out = triangle * 9 + vertex * 3;
        raw[out] = view.getFloat32(base, true);
        raw[out + 1] = view.getFloat32(base + 4, true);
        raw[out + 2] = view.getFloat32(base + 8, true);
      }
      offset += 50;
    }
    return raw;
  }

  function parseAsciiStl(text) {
    if (!/^\s*solid\b/i.test(text)) throw new Error("not an ASCII STL");
    var raw = [];
    var match;
    STL_FACET.lastIndex = 0;
    while ((match = STL_FACET.exec(text)) !== null) {
      for (var vertex = 0; vertex < 3; vertex += 1) {
        var base = 1 + vertex * 3;
        raw.push(
          Number(match[base]),
          Number(match[base + 1]),
          Number(match[base + 2])
        );
      }
    }
    if (raw.length === 0) throw new Error("STL has no triangles");
    var keyword = text.match(/\bvertex\b/gi);
    if (keyword !== null && keyword.length !== raw.length / 3) {
      throw new Error("STL has a malformed facet");
    }
    return raw;
  }

  function stlToGlb(buffer) {
    var raw = isBinaryStl(buffer)
      ? parseBinaryStl(buffer)
      : parseAsciiStl(new TextDecoder("utf-8").decode(buffer));
    if (raw.length % 9 !== 0) {
      throw new Error("STL vertex count is not a multiple of three");
    }
    var count = raw.length / 9;
    if (count === 0) throw new Error("STL has no triangles");

    var positions = new Float32Array(raw.length);
    var normals = new Float32Array(raw.length);
    var low = [Infinity, Infinity, Infinity];
    var high = [-Infinity, -Infinity, -Infinity];

    for (var triangle = 0; triangle < count; triangle += 1) {
      var base = triangle * 9;
      for (var vertex = 0; vertex < 3; vertex += 1) {
        var source = base + vertex * 3;
        var x = raw[source];
        var y = raw[source + 1];
        var z = raw[source + 2];
        if (!isFinite(x) || !isFinite(y) || !isFinite(z)) {
          throw new Error("STL vertex is not finite");
        }
        // Z-up millimetres to glTF's Y-up metres.
        var gx = x * STL_SCALE;
        var gy = z * STL_SCALE;
        var gz = -y * STL_SCALE;
        positions[source] = gx;
        positions[source + 1] = gy;
        positions[source + 2] = gz;
        low[0] = Math.min(low[0], gx);
        low[1] = Math.min(low[1], gy);
        low[2] = Math.min(low[2], gz);
        high[0] = Math.max(high[0], gx);
        high[1] = Math.max(high[1], gy);
        high[2] = Math.max(high[2], gz);
      }
      var a = base;
      var b = base + 3;
      var c = base + 6;
      var ux = positions[b] - positions[a];
      var uy = positions[b + 1] - positions[a + 1];
      var uz = positions[b + 2] - positions[a + 2];
      var vx = positions[c] - positions[a];
      var vy = positions[c + 1] - positions[a + 1];
      var vz = positions[c + 2] - positions[a + 2];
      var nx = uy * vz - uz * vy;
      var ny = uz * vx - ux * vz;
      var nz = ux * vy - uy * vx;
      var length = Math.sqrt(nx * nx + ny * ny + nz * nz);
      if (length > 0) {
        nx /= length;
        ny /= length;
        nz /= length;
      } else {
        nx = 0;
        ny = 1;
        nz = 0;
      }
      for (var normalVertex = 0; normalVertex < 3; normalVertex += 1) {
        var normalBase = base + normalVertex * 3;
        normals[normalBase] = nx;
        normals[normalBase + 1] = ny;
        normals[normalBase + 2] = nz;
      }
    }

    var binary = new Uint8Array(
      positions.byteLength + normals.byteLength
    );
    binary.set(new Uint8Array(positions.buffer), 0);
    binary.set(new Uint8Array(normals.buffer), positions.byteLength);

    var gltf = {
      asset: {version: "2.0"},
      scene: 0,
      scenes: [{nodes: [0]}],
      nodes: [{mesh: 0}],
      meshes: [{primitives: [{attributes: {POSITION: 0, NORMAL: 1}, material: 0}]}],
      materials: [
        {
          pbrMetallicRoughness: {
            // Linear, not sRGB: 0.8 rendered as near white under the studio
            // HDR, and the requested look is a light grey.
            baseColorFactor: [0.5, 0.5, 0.5, 1],
            metallicFactor: 0,
            roughnessFactor: 0.55
          },
          doubleSided: true
        }
      ],
      buffers: [{byteLength: binary.length}],
      bufferViews: [
        {
          buffer: 0,
          byteOffset: 0,
          byteLength: positions.byteLength,
          target: 34962
        },
        {
          buffer: 0,
          byteOffset: positions.byteLength,
          byteLength: normals.byteLength,
          target: 34962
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
          componentType: 5126,
          count: normals.length / 3,
          type: "VEC3"
        }
      ]
    };

    return glbFile(gltf, binary);
  }

  function loadStl(url) {
    fetch(url)
      .then(function (response) {
        if (!response.ok) throw new Error("STL download failed");
        return response.arrayBuffer();
      })
      .then(function (buffer) {
        viewer.src = URL.createObjectURL(stlToGlb(buffer));
      })
      .catch(function () {
        // The component's own load-failure state: it fetches the original
        // file as a GLB, refuses it and shows its error.
        viewer.src = url;
      });
  }

  function gridGlb(cell, cells, centre, floor) {
    var geometry = gridGeometry(cell, cells, centre, floor);
    var positions = geometry.positions;
    var colours = geometry.colours;
    var indices = geometry.indices;
    var positionData = new Float32Array(positions);
    var colourData = new Float32Array(colours);
    var indexData = new Uint32Array(indices);
    var binary = new Uint8Array(
      positionData.byteLength + colourData.byteLength + indexData.byteLength
    );
    binary.set(new Uint8Array(positionData.buffer), 0);
    binary.set(new Uint8Array(colourData.buffer), positionData.byteLength);
    binary.set(
      new Uint8Array(indexData.buffer),
      positionData.byteLength + colourData.byteLength
    );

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
        {
          primitives: [
            {attributes: {POSITION: 0, COLOR_0: 1}, indices: 2, material: 0}
          ]
        }
      ],
      materials: [
        {
          pbrMetallicRoughness: {
            // White here; the per-vertex colours carry both the tier grey and
            // the edge fade, in linear space like every glTF color.
            baseColorFactor: [1, 1, 1, 1],
            metallicFactor: 0,
            roughnessFactor: 1
          },
          doubleSided: true,
          extensions: {KHR_materials_unlit: {}},
          alphaMode: "BLEND"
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
          byteLength: colourData.byteLength,
          target: 34962
        },
        {
          buffer: 0,
          byteOffset: positionData.byteLength + colourData.byteLength,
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
          componentType: 5126,
          count: colours.length / 4,
          type: "VEC4"
        },
        {
          bufferView: 2,
          componentType: 5125,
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
    // footprint, so the model covers 2 to 20 cells and the label stays a
    // round number (1 mm, 1 cm, 10 cm, 1 m).  Rounding to the nearest power
    // of ten instead allowed up to about 47 cells, which read as noise.
    var exponent = Math.ceil(Math.log10(footprint / 20));
    // Below a micrometre the cells are past anything the label can express
    // usefully, so such a model is left without a grid.
    if (exponent < -6) return false;
    var cell = Math.pow(10, exponent);
    // The floor is about EXTENT footprints across, rounded up to whole heavy
    // cells.  An even number of heavy cells puts one on the centre lines, so
    // the heavy lattice passes through the model.
    var major = cell * MAJOR_EVERY;
    var halves = Math.max(1, Math.ceil((footprint * EXTENT) / (2 * major)));
    var cells = halves * 2 * MAJOR_EVERY;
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
      // the re-load the extra-model started: both are in the scene now.  The
      // camera has already re-framed the model alone (the floor is excluded
      // from the bounds, see the header); only the label is left to show.
      phase = "done";
      label.textContent = " \u00b7 " + labelText;
      label.hidden = false;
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

  var stlSource = viewer.getAttribute("data-stl-src");
  if (stlSource) loadStl(stlSource);
})();
