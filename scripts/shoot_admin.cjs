// Screenshots of every admin screen against the local dev stand (scripts/admin_devstand.py), at 1700 and 390 px.
//   python scripts/admin_devstand.py --fresh --port 8765 &
//   NODE_PATH=$(npm root -g) node scripts/shoot_admin.cjs http://127.0.0.1:8765 docs/screens
// Signs in like the Postiz fork does (a 60 second HS256 token posted to /cf/sso). Exits 1 on a page error, a CSP
// violation, a failed request or an HTTP status that is not 200, so it doubles as a smoke test of the real browser path.
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");

const base = process.argv[2] || "http://127.0.0.1:8765";
const out = process.argv[3] || "docs/screens";
const secret = process.env.CF_DEV_SECRET || "dev-secret-0123456789-0123456789-0123456789";
const b64 = (value) => Buffer.from(value).toString("base64url");

function mint(user, org) {
  const now = Math.floor(Date.now() / 1000);
  const body = `${b64(JSON.stringify({ alg: "HS256", typ: "JWT" }))}.${b64(JSON.stringify({
    sub: user, org, iss: "postiz-cf", aud: "content-factory", iat: now, exp: now + 60, jti: crypto.randomUUID(),
  }))}`;
  return `${body}.${crypto.createHmac("sha256", secret).update(body).digest("base64url")}`;
}

const viewports = [
  { tag: "1700", width: 1700, height: 1000 },
  { tag: "390", width: 390, height: 844, isMobile: true, deviceScaleFactor: 2 },
];
// [user, org, file name, path] ; "{slot}" is replaced by the first slot link found on /cf/approvals.
const shots = [
  ["u-admin-a", "org-a", "plan", "/cf/plan"],
  ["u-admin-a", "org-a", "inbox", "/cf/inbox"],
  ["u-admin-a", "org-a", "library", "/cf/library"],
  ["u-admin-a", "org-a", "library-history", "/cf/library?view=history"],
  ["u-admin-a", "org-a", "policy", "/cf/policy"],
  ["u-admin-a", "org-a", "channels", "/cf/channels"],
  ["u-admin-a", "org-a", "journal", "/cf/journal"],
  ["u-admin-a", "org-a", "journal-unknown", "/cf/journal?tab=unknown"],
  ["u-admin-a", "org-a", "journal-guard", "/cf/journal?tab=guard"],
  ["u-admin-a", "org-a", "members", "/cf/members"],
  ["u-admin-a", "org-a", "health", "/cf/health"],
  ["u-approver-a", "org-a", "approvals", "/cf/approvals"],
  ["u-approver-a", "org-a", "slot", "{slot}"],
  ["u-root", "org-a", "bots", "/cf/bots"],
  ["u-root", "org-a", "tenants", "/cf/tenants"],
];

(async () => {
  fs.mkdirSync(out, { recursive: true });
  const browser = await chromium.launch();
  const problems = [];
  for (const viewport of viewports) {
    const contexts = {};
    const open = async (user, org) => {
      if (!contexts[user]) {
        const context = await browser.newContext({ viewport: { width: viewport.width, height: viewport.height }, isMobile: !!viewport.isMobile,
          deviceScaleFactor: viewport.deviceScaleFactor || 1, colorScheme: "dark" });
        const response = await context.request.post(`${base}/cf/sso`, { form: { token: mint(user, org) }, maxRedirects: 0 });
        if (response.status() !== 303) throw new Error(`sign-in of ${user} answered ${response.status()}`);
        contexts[user] = context;
      }
      return contexts[user];
    };
    let slotPath = null;
    for (const [user, org, name, target] of shots) {
      const context = await open(user, org);
      const page = await context.newPage();
      page.on("pageerror", (error) => problems.push(`${name}@${viewport.tag}: pageerror ${error.message}`));
      page.on("console", (message) => {
        if (message.type() === "error") problems.push(`${name}@${viewport.tag}: console ${message.text()}`);
      });
      page.on("requestfailed", (request) => problems.push(`${name}@${viewport.tag}: request failed ${request.url()}`));
      let url = target;
      if (url === "{slot}") {
        if (!slotPath) {
          const list = await context.newPage();
          await list.goto(`${base}/cf/approvals`);
          slotPath = await list.locator('a[href^="/cf/approvals/"]').first().getAttribute("href");
          await list.close();
        }
        url = slotPath;
      }
      const response = await page.goto(base + url, { waitUntil: "networkidle" });
      if (response.status() !== 200) problems.push(`${name}@${viewport.tag}: HTTP ${response.status()}`);
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      if (overflow > 0) problems.push(`${name}@${viewport.tag}: page scrolls sideways by ${overflow}px`);
      await page.screenshot({ path: path.join(out, `${name}-${viewport.tag}.png`), fullPage: true });
      await page.close();
    }
    for (const context of Object.values(contexts)) await context.close();
  }
  // Last, through the real browser path: press Approve on the first waiting post (htmx post with the CSRF header,
  // fragment swap). Skipped quietly when the stand was already used and nothing waits.
  {
    const context = await browser.newContext({ viewport: { width: 1700, height: 1000 }, colorScheme: "dark" });
    await context.request.post(`${base}/cf/sso`, { form: { token: mint("u-approver-a", "org-a") }, maxRedirects: 0 });
    const page = await context.newPage();
    await page.goto(`${base}/cf/approvals`, { waitUntil: "networkidle" });
    const first = page.locator('a[href^="/cf/approvals/"]').first();
    if (await first.count()) {
      await first.click();
      await page.waitForSelector("#approve-panel");
      const button = page.locator('#approve-panel form[data-cf="approve-form"] button[type="submit"]');
      if (await button.count()) {
        await button.click();
        await page.waitForSelector("#approve-panel .alert-ok", { timeout: 5000 }).catch(() => problems.push("approve: no success message after the click"));
        await page.screenshot({ path: path.join(out, "slot-approved-1700.png"), fullPage: true });
      }
    }
    await context.close();
  }
  await browser.close();
  if (problems.length) {
    console.error(problems.join("\n"));
    process.exit(1);
  }
  console.log(`ok: ${shots.length * viewports.length} screenshots in ${out}`);
})();
