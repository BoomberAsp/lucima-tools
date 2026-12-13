// Run from the repo with node tools/test_equipment_fit_ui.cjs (Playwright + Chromium).
// Optional overrides: PYTHON_BIN, CHROME_PATH. No network, login or game writes.
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {execFileSync} = require("node:child_process");
const root = path.resolve(__dirname, "..");
const read = name => fs.readFileSync(path.join(root, "frontend", name), "utf8");

function fixture() {
  const source = `
import json
from tools.test_equipment_upgrade import UpgradeTests, hero, rank, upgrade, card, sample_items, parse_equipment, gear
UpgradeTests.setUpClass()
test = UpgradeTests()
test.setUp()
test.roles.extend([hero("b", "H184"), hero("c", "H124"), hero("d", "H011"), hero("e", "H142"), hero("f", "H165")])
test.items.append(gear("neck", "E0104", "Critical", ("CriticalRate", .55), [], wearer="a"))
raw = sample_items()[0]
results = {s:rank(card(raw),sort=s) for s in ("combined", "usage", "fit")}
results["upgrade"] = upgrade(card(raw))
print(json.dumps([parse_equipment(raw), results]))
`;
  const output = execFileSync(process.env.PYTHON_BIN || "python", ["-B", "-c", source],
    {cwd: root, encoding: "utf8", env: {...process.env, PYTHONUTF8: "1"}, maxBuffer: 8000000});
  return JSON.parse(output.trim().split("\n").at(-1));
}

async function run() {
  const data = fixture();
  const browser = await chromium.launch({headless: true, executablePath: process.env.CHROME_PATH});
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.route("**/*", route => route.abort());
    await page.setContent(read("index.html").replace(/<script[\s\S]*?<\/script>/gi, ""));
    await page.addStyleTag({content: read("style.css") + "\n" + read("equipment-fit.css")});
    await page.evaluate(([card, results]) => {
      window.$ = id => document.getElementById(id);
      window.activeAccount = "alpha";
      window.hideEquipPopup = () => {};
      window.testCard = card;
      window.api = async (url, request) => {
        window.lastRequest = request;
        if (request.sort === "usage" && window.pauseUsage) {
          await new Promise(resolve => { window.releaseUsage = resolve; });
        }
        return results[request.sort];
      };
    }, data);
    const app = read("app.js");
    await page.addScriptTag({content:
      app.slice(app.indexOf("const EQUIP_STAT_ICONS ="), app.indexOf("const equipCardResizeObserver")) +
      app.slice(app.indexOf("function filterEscape("), app.indexOf("function filterRuleColorStyle("))});
    await page.addScriptTag({content: read("equipment-fit.js")});
    const list = page.locator("#equipmentFitRows");
    const order = page.locator("#equipmentFitOrder");
    const owned = page.locator("#equipmentFitOwned");
    const first = list.locator("summary").first();
    for (const width of [1280, 390]) {
      await page.setViewportSize({width, height: 850});
      await page.evaluate(() => openEquipmentFit(testCard, null));
      await first.waitFor({timeout: 3000});
      assert.equal(await list.locator("summary").count(), 5);
      assert.match(await page.innerText("#equipmentFitRankNote"), /社区综合评级/);
      await first.click();
      assert.match(await list.innerText(), /浪费.*次/);
      await order.selectOption("usage");
      assert.match(await first.innerText(), /副属性利用率/);
      await order.selectOption("fit");
      assert.equal(await page.isVisible("#equipmentFitRankNote") &&
        (await page.innerText("#equipmentFitRankNote")).includes("社区综合评级"), false);
      await page.evaluate(() => { window.pauseUsage = true; });
      await order.selectOption("usage");
      await order.selectOption("upgrade");
      await page.evaluate(() => { window.releaseUsage(); window.pauseUsage = false; });
      assert.match(await page.innerText("#equipmentFitRankStatus"), /同槽替换/);
      assert.equal(await owned.isChecked(), true);
      assert.equal(await owned.isDisabled(), true);
      const request = await page.evaluate(() => lastRequest);
      assert.equal(request.account, "alpha");
      assert.equal(request.candidateScope, "owned");
      assert.equal(request.mode, "upgrade");
      assert.equal(request.equipment.source, "card");
      await page.click("#equipmentFitMore");
      assert.equal(await list.locator("summary").count(), 6);
      await list.locator("summary", {hasText: "紫烟"}).click();
      assert.match(await list.innerText(), /暴击率溢出 20% → 24%/);
      assert.equal(await page.locator("#equipmentFitDialog").evaluate(e => e.scrollWidth <= e.clientWidth + 1), true);
      await order.selectOption("combined");
      assert.equal(await owned.isChecked(), false);
      assert.equal(await owned.isDisabled(), false);
      await page.evaluate(() => dispatchEvent(new Event("lucima:account-change")));
      await page.waitForSelector("#equipmentFitDialog", {state: "hidden"});
    }
    await page.evaluate(() => { window.activeAccount = null; openEquipmentFit(testCard, null); });
    assert.equal(await order.locator("option[value=upgrade]").isDisabled(), true);
    assert.equal(await owned.isDisabled(), true);
    assert.deepEqual(errors, []);
    console.log("Equipment fit UI passed (desktop, mobile, sort race, account switch, signed out)");
  } finally {
    await browser.close();
  }
}
run().catch(error => {console.error(error); process.exitCode = 1;});
