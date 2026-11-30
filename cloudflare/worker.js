/* =====================================================================
   OPELY — the notifications helper, run for free by Cloudflare

   It only keeps the list of students who turned notifications on (and
   which stages each one follows). Opely's GitHub job reads that list and
   sends the notifications itself whenever a new lecture, lab or
   announcement is saved.

   It needs, in Cloudflare (see cloudflare/SETUP.md):
     DB       a D1 database (Cloudflare's free database), bound as "DB"
     SECRET   a secret text, the same one GitHub has as OPELY_PUSH_SECRET

     GET  /              says it is working
     POST /subscribe     { subscription, topics, lang } a student turns notifications on, or changes stages
     POST /unsubscribe   { endpoint }               a student turns them off
     GET  /list          the list, for the GitHub job only (needs the secret)
     POST /forget        { endpoints }              removes phones that no longer exist (needs the secret)

   It also counts how much Opely is used (shown to everyone on the home page):
     POST /open          { device }   Opely was opened on a phone (device: a random number made by that
                                      phone, nothing personal)
     GET  /stats                      visits: all time, today, and each of the last 7 days (people are kept, not shown)
   ===================================================================== */
const TABLE = `CREATE TABLE IF NOT EXISTS subs (
  endpoint TEXT PRIMARY KEY, sub TEXT NOT NULL, topics TEXT NOT NULL, updated TEXT NOT NULL)`;
const PAGE = 500;

// ----- How much Opely is used -----
const TIME_ZONE = "Asia/Baghdad"; // a new day starts at midnight here
const MOST_A_DAY = 30;            // one phone counts at most 30 visits a day (a stuck page or a joker can't inflate it)
const START_VISITS = 187;         // the all-time visits start from this number (added when they are shown)
const KEEP_DAYS = 45;             // each phone's daily line is kept this long (the totals are kept for ever)
const COUNTER_TABLES = [
  "CREATE TABLE IF NOT EXISTS opens (day TEXT NOT NULL, device TEXT NOT NULL, n INTEGER NOT NULL, PRIMARY KEY (day, device))",
  "CREATE TABLE IF NOT EXISTS days (day TEXT PRIMARY KEY, opens INTEGER NOT NULL, people INTEGER NOT NULL)",
  "CREATE TABLE IF NOT EXISTS devices (device TEXT PRIMARY KEY, first TEXT NOT NULL)",
  "CREATE TABLE IF NOT EXISTS totals (name TEXT PRIMARY KEY, value INTEGER NOT NULL)"
];
let counterReady = false;
async function readyCounter(env) {
  if (counterReady) return;
  await env.DB.batch(COUNTER_TABLES.map(sql => env.DB.prepare(sql)));
  counterReady = true;
}
// A day as "2026-11-30", in Opely's time zone
const dayOf = date => new Intl.DateTimeFormat("en-CA", { timeZone: TIME_ZONE, year: "numeric", month: "2-digit", day: "2-digit" }).format(date);
const daysBack = n => dayOf(new Date(Date.now() - n * 86400000));
let statsMemory = null; // the last answer to /stats, kept a minute so busy moments read the database less

// Visits for everyone to see: all time, today, and each of the last 7 days.
// (People, the different phones, stay in the database: they are not shown.)
async function readStats(env) {
  const week = Array.from({ length: 7 }, (_, i) => daysBack(6 - i));
  const [dayRows, totalRows] = await env.DB.batch([
    env.DB.prepare("SELECT day, opens, people FROM days WHERE day >= ?1").bind(week[0]),
    env.DB.prepare("SELECT name, value FROM totals")
  ]);
  const byDay = Object.fromEntries((dayRows.results || []).map(row => [row.day, row]));
  const totals = Object.fromEntries((totalRows.results || []).map(row => [row.name, row.value]));
  const days = week.map(day => ({ day: day, opens: byDay[day] ? byDay[day].opens : 0, people: byDay[day] ? byDay[day].people : 0 }));
  const since = totals.since ? String(totals.since).replace(/^(\d{4})(\d{2})(\d{2})$/, "$1-$2-$3") : null;
  // Only visits are shown to everyone; people (different phones) stay in the database, for us
  const stats = {
    total: { opens: START_VISITS + (totals.opens || 0) },
    today: { opens: days[6].opens },
    days: days.map(day => ({ day: day.day, opens: day.opens })),
    since: since
  };
  statsMemory = { at: Date.now(), stats: stats };
  return stats;
}

export default {
  async fetch(request, env) {
    const cors = {
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type, Authorization"
    };
    const reply = (body, status = 200) => new Response(JSON.stringify(body), {
      status: status, headers: Object.assign({ "Content-Type": "application/json" }, cors) });
    if (request.method === "OPTIONS") return new Response(null, { headers: cors });

    const path = new URL(request.url).pathname.replace(/\/+$/, "") || "/";
    const allowed = () => !!env.SECRET && request.headers.get("Authorization") === "Bearer " + env.SECRET;
    if (!env.DB) return reply({ error: "The database isn’t connected. Bind a D1 database as DB." }, 500);

    try {
      if (path === "/" && request.method === "GET") return reply({ ok: true, name: "Opely notifications" });

      if (path === "/subscribe" && request.method === "POST") {
        const body = await request.json();
        const sub = body.subscription || {};
        const keys = sub.keys || {};
        const topics = Array.isArray(body.topics) ? body.topics : [];
        if (typeof sub.endpoint !== "string" || !sub.endpoint.startsWith("https://") || sub.endpoint.length > 1000 ||
            typeof keys.p256dh !== "string" || typeof keys.auth !== "string") return reply({ error: "Not a notification address." }, 400);
        if (topics.length > 60 || !topics.every(topic => typeof topic === "string" && /^[a-z0-9-]{1,60}$/.test(topic))) {
          return reply({ error: "Unknown stages." }, 400);
        }
        await env.DB.prepare(TABLE).run();
        const clean = JSON.stringify({ endpoint: sub.endpoint, keys: { p256dh: keys.p256dh, auth: keys.auth },
          lang: body.lang === "ar" ? "ar" : "en" });
        await env.DB.prepare(`INSERT INTO subs (endpoint, sub, topics, updated) VALUES (?1, ?2, ?3, ?4)
          ON CONFLICT(endpoint) DO UPDATE SET sub = ?2, topics = ?3, updated = ?4`)
          .bind(sub.endpoint, clean, JSON.stringify(topics), new Date().toISOString()).run();
        return reply({ ok: true });
      }

      if (path === "/unsubscribe" && request.method === "POST") {
        const body = await request.json();
        if (typeof body.endpoint === "string") {
          await env.DB.prepare(TABLE).run();
          await env.DB.prepare("DELETE FROM subs WHERE endpoint = ?1").bind(body.endpoint).run();
        }
        return reply({ ok: true });
      }

      if (path === "/list" && request.method === "GET") {
        if (!allowed()) return reply({ error: "Not allowed." }, 401);
        await env.DB.prepare(TABLE).run();
        const after = new URL(request.url).searchParams.get("after") || "";
        const rows = (await env.DB.prepare("SELECT endpoint, sub, topics FROM subs WHERE endpoint > ?1 ORDER BY endpoint LIMIT ?2")
          .bind(after, PAGE).all()).results || [];
        return reply({
          subs: rows.map(row => { const sub = JSON.parse(row.sub);
            return { subscription: { endpoint: sub.endpoint, keys: sub.keys }, lang: sub.lang || "en", topics: JSON.parse(row.topics) }; }),
          next: rows.length === PAGE ? rows[rows.length - 1].endpoint : null
        });
      }

      // Opely was opened. Sent as plain text (no permission round-trip), so it costs the phone nothing
      if (path === "/open" && request.method === "POST") {
        let body = {};
        try { body = JSON.parse(await request.text()); } catch (error) { body = {}; }
        const device = typeof body.device === "string" ? body.device.toLowerCase() : "";
        if (!/^[a-z0-9-]{8,64}$/.test(device)) return reply({ error: "Not a device number." }, 400);
        await readyCounter(env);
        const today = dayOf(new Date());
        const row = await env.DB.prepare(`INSERT INTO opens (day, device, n) VALUES (?1, ?2, 1)
          ON CONFLICT(day, device) DO UPDATE SET n = n + 1 RETURNING n`).bind(today, device).first();
        const n = row ? row.n : MOST_A_DAY + 1;
        if (n > MOST_A_DAY) return reply({ ok: true, stats: await readStats(env) });
        const first = n === 1; // this phone's first visit today
        const steps = [
          env.DB.prepare(`INSERT INTO days (day, opens, people) VALUES (?1, 1, ?2)
            ON CONFLICT(day) DO UPDATE SET opens = opens + 1, people = people + ?2`).bind(today, first ? 1 : 0),
          env.DB.prepare(`INSERT INTO totals (name, value) VALUES ('opens', 1) ON CONFLICT(name) DO UPDATE SET value = value + 1`),
          env.DB.prepare(`INSERT OR IGNORE INTO totals (name, value) VALUES ('since', ?1)`).bind(Number(today.replace(/-/g, "")))
        ];
        if (first) steps.push(env.DB.prepare("INSERT OR IGNORE INTO devices (device, first) VALUES (?1, ?2)").bind(device, today));
        const done = await env.DB.batch(steps);
        if (first && done[3] && done[3].meta && done[3].meta.changes) { // a phone never seen before
          await env.DB.prepare(`INSERT INTO totals (name, value) VALUES ('people', 1) ON CONFLICT(name) DO UPDATE SET value = value + 1`).run();
        }
        if (first && Math.random() < 0.02) { // now and then: forget old daily lines
          await env.DB.prepare("DELETE FROM opens WHERE day < ?1").bind(daysBack(KEEP_DAYS)).run();
        }
        return reply({ ok: true, stats: await readStats(env) }); // the new numbers, this visit included
      }

      // The numbers, for everyone: all time, today, and each of the last 7 days
      if (path === "/stats" && request.method === "GET") {
        if (statsMemory && Date.now() - statsMemory.at < 15000) return reply(statsMemory.stats);
        await readyCounter(env);
        return reply(await readStats(env));
      }

      if (path === "/forget" && request.method === "POST") {
        if (!allowed()) return reply({ error: "Not allowed." }, 401);
        const body = await request.json();
        const endpoints = (Array.isArray(body.endpoints) ? body.endpoints : []).filter(e => typeof e === "string").slice(0, 500);
        for (const endpoint of endpoints) await env.DB.prepare("DELETE FROM subs WHERE endpoint = ?1").bind(endpoint).run();
        return reply({ ok: true, removed: endpoints.length });
      }

      return reply({ error: "Not found." }, 404);
    } catch (error) {
      return reply({ error: String(error && error.message || error) }, 500);
    }
  }
};
