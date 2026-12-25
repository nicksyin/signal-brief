import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const html = readFileSync(new URL("../brief_runner/flagship_index.html", import.meta.url), "utf8");
const code = html.slice(html.indexOf("function heroCoverUrl"), html.indexOf("// Horizontal scroll arrows helper"));
const bbc = "https://ichef.bbci.co.uk/ace/standard/240/cpsprodpb/b6f5/live/example.jpg";

function load() {
  const drops = [];
  const context = { URL, setTimeout, clearTimeout, window: { _dropImg(img) { drops.push(img); img.isConnected = false; } } };
  vm.runInNewContext(code, context);
  return { context, drops };
}

function image({ width = 0, height = 0, complete = false, fallback = null, cardFallback = null, isHero = true, frameWidth = 680, frameHeight = 330 } = {}) {
  const listeners = new Map();
  const classes = new Set();
  const img = {
    complete, naturalWidth: width, naturalHeight: height, isConnected: true,
    src: "primary", classList: { add(className) { classes.add(className); } },
    getAttribute(name) {
      if (name === "data-hero-original") return fallback;
      if (name === "data-fallback-src") return cardFallback;
      return null;
    },
    hasAttribute(name) { return name === "data-hero-cover" && isHero; },
    closest(name) { return name === ".hero-media" && isHero ? { clientWidth: frameWidth, clientHeight: frameHeight } : null; },
    addEventListener(name, cb) { listeners.set(name, cb); },
    removeEventListener(name) { listeners.delete(name); },
    emit(name) { listeners.get(name)?.(); },
  };
  return { img, classes };
}

test("upgrade BBC standard and ws photos, but never rewrite other providers", () => {
  const { context } = load();
  assert.equal(context.heroCoverUrl(bbc), bbc.replace("/240/", "/1280/"));
  const bbcWs = bbc.replace("/standard/", "/ws/");
  assert.equal(context.heroCoverUrl(bbcWs), bbcWs.replace("/240/", "/1280/"));
  assert.equal(context.heroCoverUrl(bbc.replace("/240/", "/1600/")), bbc.replace("/240/", "/1600/"));
  const other = bbc.replace("ichef.bbci.co.uk", "example.test");
  assert.equal(context.heroCoverUrl(other), other);
  assert.match(html, /data-hero-cover[^\n]*src="\$\{esc\(coverSrc\)\}"/);
  assert.match(html, /sub-thumb-wrap[^\n]*src="\$\{esc\(subSrc\)\}"/);
});

test("verified large images appear and a loaded thumbnail does not", () => {
  const { context, drops } = load();
  const hd = image({width: 1280, height: 718, complete: true});
  const tiny = image({width: 240, height: 134, complete: true});
  context.attachImageGuards({ querySelectorAll() { return [hd.img, tiny.img]; } });
  assert.equal(hd.classes.has("loaded"), true);
  assert.equal(tiny.classes.has("loaded"), false);
  assert.deepEqual(drops, [tiny.img]);
  const wideButTooShort = image({width: 1500, height: 200, complete: true});
  assert.equal(context.heroCoverFits(wideButTooShort.img), false);
});

test("failed upgrades retry the original once but only display it if large enough", () => {
  const { context, drops } = load();
  const sufficient = image({fallback: bbc});
  const thumbnail = image({fallback: bbc});
  for (const { img } of [sufficient, thumbnail]) {
    context.guardHeroCover(img);
    img.emit("error");
    assert.equal(img.src, bbc);
  }
  Object.assign(sufficient.img, {naturalWidth: 1000, naturalHeight: 563});
  Object.assign(thumbnail.img, {naturalWidth: 240, naturalHeight: 134});
  sufficient.img.emit("load");
  thumbnail.img.emit("load");
  assert.equal(sufficient.classes.has("loaded"), true);
  assert.deepEqual(drops, [thumbnail.img]);
});

test("small card thumbnails remain allowed and fallback once on upgrade error", () => {
  const { context, drops } = load();
  const card = image({width: 240, height: 134, complete: true, isHero: false});
  const upgraded = image({cardFallback: bbc, isHero: false});
  context.attachImageGuards({ querySelectorAll() { return [card.img, upgraded.img]; } });
  assert.equal(card.classes.has("loaded"), true);
  upgraded.img.emit("error");
  assert.equal(upgraded.img.src, bbc);
  upgraded.img.emit("load");
  assert.equal(upgraded.classes.has("loaded"), true);
  assert.equal(drops.length, 0);
});
