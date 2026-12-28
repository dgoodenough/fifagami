"use strict";
/* Browser smoke tests: does the page work, not just the data behind it.

       node --test tests/browser/*.test.js

   docs/data is rewritten by a robot every day, so nothing here pins a figure or a fixture:
   every expectation is worked out from the JSON being served, and the one test that needs a
   scheduled match invents it. Any script error on any page fails the test that saw it. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { after, before, test } = require("node:test");
const { chromium } = require("playwright");

const DOCS = path.join(__dirname, "..", "..", "docs");
const TYPES = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css",
                ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png" };
const data = name => JSON.parse(fs.readFileSync(path.join(DOCS, "data", name), "utf8"));

const { members } = data("members.json");
const played = { men: new Map(), women: new Map() };
for (const g of ["men", "women"]) {
  for (const [i, j, n, first] of data(`matrix_${g}.json`).pairs) {
    played[g].set(`${i},${j}`, { n, first });
  }
}
const teamId = name => members.find(m => m.name === name).id;
const num = n => n.toLocaleString("en-US");

let server, base, browser;
before(async () => {
  server = http.createServer((req, res) => {
    const { pathname } = new URL(req.url, "http://x");
    const file = path.join(DOCS, pathname === "/" ? "index.html" : path.normalize(pathname));
    if (!file.startsWith(DOCS) || !fs.existsSync(file)) { res.writeHead(404).end(); return; }
    res.writeHead(200, { "content-type": TYPES[path.extname(file)] || "text/plain" });
    fs.createReadStream(file).pipe(res);
  });
  await new Promise(done => server.listen(0, "127.0.0.1", done));
  base = `http://127.0.0.1:${server.address().port}/`;
  browser = await chromium.launch();
});
after(async () => { await browser?.close(); server?.close(); });

// Open the page, wait for the data, run the body, then insist nothing threw along the way.
function pageTest(name, query, body, { upcoming, ...options } = {}) {
  test(name, async () => {
    const context = await browser.newContext(
      { viewport: { width: 1440, height: 900 }, locale: "en-US", ...options });
    try {
      const page = await context.newPage();
      page.setDefaultTimeout(10_000);
      const errors = [];
      page.on("pageerror", e => errors.push(e.message));
      page.on("console", m => { if (m.type() === "error") errors.push(m.text()); });
      await page.route(url => !url.href.startsWith(base),
        r => r.fulfill({ contentType: "text/javascript", body: "" }));   // the page counter
      if (upcoming) await page.route("**/data/upcoming.json*", r => r.fulfill({ json: upcoming }));
      await page.goto(base + query);
      await page.waitForFunction(() => !document.getElementById("loading")
        && document.getElementById("headline").textContent);
      await body(page);
      assert.deepEqual(errors, [], "the page raised errors");
    } finally { await context.close(); }
  });
}
const text = (page, sel) => page.locator(sel).innerText();
// Where on the canvas a pairing is drawn. `row` picks which side of the diagonal.
const cellPoint = (page, row, col) => page.evaluate(([r, c]) => {
  const box = canvas.getBoundingClientRect();
  return { x: box.left + MARGIN + S.tx + (S.order.indexOf(c) + .5) * S.cell,
           y: box.top + MARGIN + S.ty + (S.order.indexOf(r) + .5) * S.cell };
}, [row, col]);

pageTest("the grid loads and counts what the data says", "", async page => {
  const line = await text(page, "#headline");
  assert.ok(line.includes(num(played.men.size)), line);
  assert.ok(line.includes(num(played.women.size)), line);
  const colours = await page.evaluate(() => {
    const px = mainCtx.getImageData(0, 0, canvas.width, canvas.height).data;
    const seen = new Set();
    for (let i = 0; i < px.length; i += 4) seen.add(`${px[i]},${px[i + 1]},${px[i + 2]}`);
    return seen.size;
  });
  assert.ok(colours > 10, `the canvas looks blank (${colours} colours)`);
});

pageTest("folding and unfolding", "", async page => {
  await page.click("#tab-shut");
  await page.waitForFunction(() => !S.folding);
  const both = [...played.men.keys()].filter(k => played.women.has(k)).length;
  assert.ok((await text(page, "#headline")).startsWith(num(both)));
  assert.ok(await page.locator("#legend-folded").isVisible());
  await page.waitForURL(/fold=1/);
  await page.click("#tab-open");
  await page.waitForFunction(() => !S.folding);
  assert.ok((await text(page, "#headline")).startsWith(num(played.men.size)));
});

{
  // Two teams that have met in neither game, with an invented date a month from now.
  const [a, b] = (() => {
    for (const x of members) for (const y of members) {
      const k = `${x.id},${y.id}`;
      if (x.id < y.id && !played.men.has(k) && !played.women.has(k)) return [x, y];
    }
  })();
  const when = new Date(Date.now() + 30 * 864e5).toISOString().slice(0, 10);
  const upcoming = { men: [[a.id, b.id, when, "Test Cup"]], women: [] };
  for (const [name, query] of [["unfolded", "?up=1"], ["folded", "?up=1&fold=1"]]) {
    pageTest(`an upcoming first meeting says when, ${name}`, query, async page => {
      // The men's half is above the diagonal, so the earlier team is the row.
      const [row, col] = await page.evaluate(([x, y]) =>
        S.order.indexOf(x) < S.order.indexOf(y) ? [x, y] : [y, x], [a.id, b.id]);
      const at = await cellPoint(page, row, col);
      await page.mouse.move(at.x, at.y);
      const tip = await text(page, "#tooltip");
      for (const want of [a.name, b.name, when, "Test Cup"]) assert.ok(tip.includes(want), tip);
    }, { upcoming });
  }
  pageTest("the fixtures view lists it", "?view=fixtures", async page => {
    const list = await text(page, "#view-fixtures");
    assert.ok(list.includes(a.name) && list.includes(b.name) && list.includes("Test Cup"), list);
  }, { upcoming });
}

pageTest("clicking a cell opens its head-to-head", "", async page => {
  const [key, { n }] = [...played.men].sort((x, y) => y[1].n - x[1].n)[0];
  const [i, j] = key.split(",").map(Number);
  const at = await cellPoint(page, i, j);
  await page.mouse.click(at.x, at.y);
  const card = page.locator("#detail");
  await card.locator(".mlist").first().waitFor();
  assert.ok((await card.innerText()).includes(`${n} meetings`));
  await page.keyboard.press("Escape");
  assert.ok(await card.isHidden());
});

for (const view of ["oneoffs", "misses", "path"]) {
  pageTest(`the ${view} view has rows`, `?view=${view}`, async page => {
    assert.ok(await page.locator(`#view-${view} .lv-row`).count() > 0);
  });
}

pageTest("facts agree with the pages they link to", "?view=oneoffs", async page => {
  const { facts } = data("facts.json");
  const stat = view => facts.filter(f => f.url === `?view=${view}`).map(f => f.stat);
  const big = () => text(page, "#headline .big");
  assert.ok(stat("oneoffs").includes(await big()), "one-offs");
  await page.click('#views [data-view="misses"]');
  assert.deepEqual(stat("misses"), [await big()]);
});

{
  // What each list should hold, worked out from the matrices for one game or for both.
  const games = { both: ["men", "women"], men: ["men"], women: ["women"] };
  const total = game => {
    const sum = new Map();
    for (const g of games[game]) for (const [k, v] of played[g]) sum.set(k, (sum.get(k) || 0) + v.n);
    return sum;
  };
  const once = game => num([...total(game).values()].filter(n => n === 1).length);
  const topShared = game => {
    const met = new Map(members.map(m => [m.id, new Set()]));
    for (const k of total(game).keys()) {
      const [i, j] = k.split(",").map(Number);
      met.get(i).add(j); met.get(j).add(i);
    }
    let best = 0;
    for (const [i, a] of met) for (const [j, b] of met) {
      if (i < j && !a.has(j)) best = Math.max(best, [...a].filter(x => b.has(x)).length);
    }
    return String(best);
  };

  pageTest("the lists can count one game or both", "?view=oneoffs", async page => {
    const big = () => text(page, "#headline .big");
    const pick = game => page.click(`#game-tabs [data-game="${game}"]`);
    assert.equal(await big(), once("both"));
    for (const game of ["women", "men"]) {
      await pick(game);
      assert.equal(await big(), once(game));
      await page.waitForURL(new RegExp(`g=${game}`));
    }
    await page.click('#views [data-view="misses"]');         // the choice carries over
    assert.equal(await big(), topShared("men"));
    await pick("women");
    assert.equal(await big(), topShared("women"));
    await pick("both");
    assert.equal(await big(), topShared("both"));
    await page.waitForURL(url => !url.searchParams.has("g"));
    await page.click('#views [data-view="grid"]');
    assert.ok(await page.locator("#game-bar").isHidden());
  });

  pageTest("a link to one game opens on it", "?view=oneoffs&g=women", async page => {
    assert.equal(await text(page, "#headline .big"), once("women"));
    assert.equal(await page.locator('#game-tabs [aria-selected="true"]').getAttribute("data-game"),
                 "women");
  });

  pageTest("Connect only walks through the game chosen", "?view=path&g=women", async page => {
    const [a, b] = await page.evaluate(() => [S.path.a, S.path.b]);
    const hops = await page.locator("#view-path .lv-row").evaluateAll(rows =>
      rows.map(r => [+r.dataset.a, +r.dataset.b].sort((x, y) => x - y).join()));
    if (hops.length) {
      for (const hop of hops) assert.ok(played.women.has(hop), `women never played ${hop}`);
    } else {
      const idle = id => ![...played.women.keys()].some(k => k.split(",").includes(String(id)));
      assert.ok(idle(a) || idle(b), "no chain, though both teams have played");
    }
  });
}

pageTest("Connect survives an empty filter, and recovers", "?view=path", async page => {
  await page.click("#confed-none");
  assert.match(await text(page, "#view-path"), /No teams are in the current filter/);
  await page.click("#confed-all");
  assert.ok(await page.locator("#view-path .lv-row").count() > 0);
});
pageTest("Connect opens from a link with nothing selected", "?view=path&confed=none", async page => {
  assert.match(await text(page, "#view-path"), /No teams are in the current filter/);
});

pageTest("the single-team page follows the timeline", `?teams=${teamId("Brazil")}`, async page => {
  const brazil = teamId("Brazil");
  const opponents = (g, year) => new Set([...played[g]]
    .filter(([k, v]) => k.split(",").map(Number).includes(brazil) && v.first <= year)
    .map(([k]) => k));
  const expected = year => {
    const men = opponents("men", year), women = opponents("women", year);
    const both = [...men].filter(k => women.has(k)).length;
    return [both, men.size - both, women.size - both];
  };
  const shown = async () => (await text(page, ".tf-sum")).match(/\d+/g).slice(0, 3).map(Number);
  assert.deepEqual(await shown(), expected(9999));
  await page.evaluate(() => {
    const scrub = document.getElementById("year-scrub");
    scrub.value = "1930";
    scrub.dispatchEvent(new Event("input"));
  });
  assert.deepEqual(await shown(), expected(1930));
  assert.notDeepEqual(expected(1930), expected(9999));
  // The counts arrive with the per-pair years, and nothing listed was last played after 1930.
  await page.waitForFunction(() => !document.querySelector(".tf-list").textContent.includes("…"));
  const last = await page.locator(".tf-last").allInnerTexts();
  assert.ok(last.filter(Boolean).length > 0 && last.every(y => !y || +y <= 1930), last.join());
});

pageTest("a phone gets the grid without sideways scrolling", "", async page => {
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  assert.ok(await page.locator("#grid").isVisible());
}, { viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });

pageTest("the game switch fits a phone", "?view=oneoffs", async page => {
  const cramped = await page.locator("#game-tabs button").evaluateAll(all => all
    .filter(b => b.scrollWidth > b.clientWidth || b.getBoundingClientRect().right > innerWidth)
    .map(b => b.textContent));
  assert.deepEqual(cramped, []);
}, { viewport: { width: 320, height: 640 }, isMobile: true, hasTouch: true });

pageTest("the fact strip stays on the grid", "", async page => {
  const strip = page.locator("#factstrip");
  await strip.waitFor({ state: "visible" });
  for (const view of ["fixtures", "oneoffs", "misses", "path"]) {
    await page.click(`#views [data-view="${view}"]`);
    assert.ok(await strip.isHidden(), view);
  }
  await page.click('#views [data-view="grid"]');
  assert.ok(await strip.isVisible());
});
