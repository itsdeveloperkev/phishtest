/**
 * Check-in Worker v2: check-in only, no check-out.
 *
 * Opening a personal signed link (/c/<token>) in a browser checks the person
 * in automatically (a browser that says it's automated gets a button instead).
 * One-time: opening the link again later shows the same finished page.
 *
 *   GET  /c/<token>             check-in page (the GET records nothing; the page's JS POSTs)
 *   POST /c/<token>             record the check-in (only the first one counts)
 *   GET  /healthz
 *
 * Admin (needs  Authorization: Bearer <ADMIN_KEY>, otherwise 404):
 *   GET  /admin/ping            "ok" if the key matches
 *   GET  /admin/export.csv      every check-in as CSV
 *   PUT  /admin/page            set heading, message, prompt, button (JSON, from page.txt)
 *   POST /admin/revoke          disable link ids (one per line in the body)
 *
 * Secrets: CHECKIN_SECRET (signs links), ADMIN_KEY. Both are generated and
 * uploaded by `./checkin.py setup` on the Linux box.
 */

const enc = new TextEncoder();
const dec = new TextDecoder();

function b64urlEncode(bytes) {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function b64urlDecode(str) {
  const s = str.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (str.length % 4)) % 4);
  return Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
}

function safeEqual(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

/** Returns {n: name, i: link_id} for a genuine, unrevoked link, else null. */
async function verify(token, env) {
  try {
    if (!env.CHECKIN_SECRET) return null;
    const [payload, sig, extra] = token.split(".");
    if (!payload || !sig || extra !== undefined) return null;
    const key = await crypto.subtle.importKey(
      "raw", enc.encode(env.CHECKIN_SECRET), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    const mac = new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(payload)));
    if (!safeEqual(sig, b64urlEncode(mac.slice(0, 16)))) return null;
    const data = JSON.parse(dec.decode(b64urlDecode(payload)));
    if (!data.n || !data.i) return null;
    const revoked = await env.DB.prepare("SELECT 1 FROM revoked WHERE link_id = ?").bind(data.i).first();
    return revoked ? null : data;
  } catch {
    return null;
  }
}

function localParts(date, tz) {
  return Object.fromEntries(new Intl.DateTimeFormat("en-US", {
    timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  }).formatToParts(date).map((p) => [p.type, p.value]));
}

const localDay = (date, tz) => { const p = localParts(date, tz); return `${p.year}-${p.month}-${p.day}`; };
const localStamp = (date, tz) => {
  const p = localParts(date, tz);
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second}`;
};
const niceTime = (iso, tz) => new Intl.DateTimeFormat("en-US",
                                                      { timeZone: tz, hour: "numeric", minute: "2-digit" }).format(new Date(iso));

                                                      async function existingCheckin(env, linkId) {
                                                        return env.DB.prepare("SELECT time_utc FROM attendance WHERE link_id = ? ORDER BY id LIMIT 1").bind(linkId).first();
                                                      }

                                                      /** One-time check-in: insert only if this link has never checked in. Returns the check-in time. */
                                                      async function checkIn(env, request, data) {
                                                        const now = new Date();
                                                        await env.DB.prepare(
                                                          `INSERT OR IGNORE INTO attendance (link_id, name, day_local, time_utc, time_local, ip, user_agent)
                                                          SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7
                                                          WHERE NOT EXISTS (SELECT 1 FROM attendance WHERE link_id = ?1)`
                                                        ).bind(
                                                          data.i, data.n, localDay(now, env.TZ_NAME),
                                                               now.toISOString().replace(/\.\d{3}Z$/, "+00:00"),
                                                               localStamp(now, env.TZ_NAME),
                                                               request.headers.get("CF-Connecting-IP") || "",
                                                               (request.headers.get("User-Agent") || "").slice(0, 300),
                                                        ).run();
                                                        return (await existingCheckin(env, data.i)).time_utc;
                                                      }

                                                      /* ---- Page text --------------------------------------------------------
                                                       * All of this comes from page.txt on the Linux box (./checkin.py page
                                                       * uploads it). These are only the fallbacks.
                                                       * {name} = person's name, {time} = check-in time, {date} = check-in date. */
                                                      const DEFAULT_TEXT = {
                                                        heading: "Hi {name}",
                                                        message: "You're checked in. Thank you!",
                                                        prompt: "Please Wait",   // shown while the check-in happens
                                                        button: "Click Here",         // only shown if the browser looks automated, or the check-in failed
                                                      };

                                                      async function pageText(env) {
                                                        const row = await env.DB.prepare("SELECT value FROM settings WHERE key = 'page'").first().catch(() => null);
                                                        let saved = {};
                                                        try { saved = JSON.parse(row?.value || "{}"); } catch {}
                                                        return {
                                                          heading: saved.heading?.trim() || DEFAULT_TEXT.heading,
                                                          message: saved.message?.trim() || DEFAULT_TEXT.message,
                                                          prompt: saved.prompt?.trim() || DEFAULT_TEXT.prompt,
                                                          button: saved.button?.trim() || DEFAULT_TEXT.button,
                                                        };
                                                      }

                                                      function fill(template, name, timeUtc, tz) {
                                                        const when = new Date(timeUtc);
                                                        return template
                                                        .replaceAll("{name}", name)
                                                        .replaceAll("{time}", new Intl.DateTimeFormat("en-US", { timeZone: tz, hour: "numeric", minute: "2-digit" }).format(when))
                                                        .replaceAll("{date}", new Intl.DateTimeFormat("en-US", { timeZone: tz, weekday: "short", day: "numeric", month: "short" }).format(when));
                                                      }

                                                      const esc = (s) => String(s).replace(/[&<>"']/g, (c) =>
                                                      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

                                                      const STYLE = `
                                                      :root{--bg:#f6f5f2;--card:#fff;--fg:#1c1c1a;--muted:#6b6a65;--ok:#1f7a4d;--ok-soft:#e3f1e9;--bad:#b0412e;--line:#e4e2dc}
                                                      @media (prefers-color-scheme:dark){:root{--bg:#141413;--card:#1e1e1c;--fg:#eceae4;--muted:#9a988f;--ok:#3fae74;--ok-soft:#1d3327;--bad:#e0674f;--line:#2e2d2a}}
                                                      *{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--fg);
                                                        font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;padding:16px}
                                                        .card{width:100%;max-width:400px;background:var(--card);border:1px solid var(--line);border-radius:16px;padding:32px 24px;text-align:center}
                                                        .badge{width:56px;height:56px;border-radius:50%;margin:0 auto 16px;display:grid;place-items:center;background:var(--line);color:var(--muted)}
                                                        .done .badge{background:var(--ok-soft);color:var(--ok)}.fail .badge{color:var(--bad)}
                                                        .badge svg{width:28px;height:28px}.badge img{width:100%;height:100%;border-radius:50%;object-fit:cover}.tick{display:none}.done .tick{display:block}.done .wait{display:none}
                                                        h1{font-size:1.35rem;margin:0 0 8px}
                                                        .status{color:var(--muted);margin:0;white-space:pre-line}.done .status{color:var(--fg);font-size:1.05rem}
                                                        button{margin-top:20px;width:100%;border:0;border-radius:12px;padding:14px;font:600 1rem system-ui,sans-serif;color:#fff;background:var(--ok);cursor:pointer}`;

                                                        /* Images from the public/ folder on the Linux box (set by checkin.py at deploy):
                                                         * LOGO replaces the tick, BACKGROUND fills the page behind the card. */
                                                        let IMG = { logo: "", background: "" };

                                                        function shell(title, body) {
                                                          const bg = IMG.background ? `body{background:#111 url("${esc(IMG.background)}") center/cover no-repeat}` : "";
                                                          return `<!doctype html>
                                                          <html lang="en"><head><meta charset="utf-8">
                                                          <meta name="viewport" content="width=device-width,initial-scale=1">
                                                          <meta name="robots" content="noindex">
                                                          <title>${esc(title)}</title><style>${STYLE}${bg}</style></head><body>${body}</body></html>`;
                                                        }

                                                        /** message: filled-in text if checked in, else null.
                                                         *  A real browser checks in automatically on load. If the browser says it's
                                                         *  automated (navigator.webdriver / "Headless", as email-security sandboxes
                                                         *  often do), it shows the button instead of checking in, so a scanner
                                                         *  opening the link doesn't count. ./checkin.py pull flags any that slip by. */
                                                        function page(heading, message, text) {
                                                          const done = message !== null;
                                                          const script = done ? "" : `
                                                          <script>
                                                          const go = document.getElementById("go"), btn = document.getElementById("btn");
                                                          const status = document.getElementById("status");
                                                          go.hidden = true;
                                                          function checkIn() {
                                                            btn.disabled = true;
                                                            fetch(location.pathname, {method: "POST", headers: {"Accept": "application/json"}})
                                                            .then(r => { if (!r.ok) throw 0; return r.json(); })
                                                            .then(d => {
                                                              document.getElementById("card").classList.add("done");
                                                              status.textContent = d.message;
                                                              go.remove();
                                                            })
                                                            .catch(() => {
                                                              btn.disabled = false;
                                                              go.hidden = false;
                                                              document.getElementById("card").classList.add("fail");
                                                              status.textContent = "Couldn't check you in. Please try again.";
                                                            });
                                                          }
                                                          go.addEventListener("submit", (ev) => { ev.preventDefault(); checkIn(); });
                                                          if (navigator.webdriver || /headless/i.test(navigator.userAgent)) {
                                                            go.hidden = false;
                                                            status.textContent = "Tap the button to check in.";
                                                          } else checkIn();
                                                          </script>`;
                                                          return shell("Check in", `<main class="card${done ? " done" : ""}" id="card">
                                                          <div class="badge" aria-hidden="true">
                                                          ${IMG.logo ? `<img class="tick" src="${esc(IMG.logo)}" alt="">` : `<svg class="tick" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>`}
                                                          <svg class="wait" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="8"/><path d="M12 8v4l2.5 2"/></svg>
                                                          </div>
                                                          <h1>${esc(heading)}</h1>
                                                          <p class="status" id="status">${esc(done ? message : text.prompt)}</p>${done ? "" : `
                                                            <form method="post" id="go"><button id="btn">${esc(text.button)}</button></form>`}${script}
                                                            </main>`);
                                                        }

                                                        const notFoundPage = () => shell("Link not valid", `<main class="card fail">
                                                        <h1>This link isn't valid</h1><p class="status">Ask for a new check-in link.</p></main>`);

                                                        const HTML_HEADERS = {
                                                          "Content-Type": "text/html; charset=utf-8",
                                                          "Cache-Control": "no-store",
                                                          "Referrer-Policy": "no-referrer",
                                                          "X-Robots-Tag": "noindex",
                                                        };

                                                        function csvCell(v) {
                                                          let s = String(v ?? "");
                                                          // Stop spreadsheets treating a value as a formula (e.g. a User-Agent of "=HYPERLINK(...)").
                                                          if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;
                                                          return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
                                                        }

                                                        async function admin(request, env, path) {
                                                          const auth = request.headers.get("Authorization") || "";
                                                          if (!env.ADMIN_KEY || !safeEqual(auth, `Bearer ${env.ADMIN_KEY}`)) return new Response("", { status: 404 });

                                                          if (path === "/admin/ping" && request.method === "GET") return new Response("ok");

                                                          if (path === "/admin/export.csv" && request.method === "GET") {
                                                            const cols = ["link_id", "name", "day_local", "time_local", "time_utc", "ip", "user_agent"];
                                                            const { results } = await env.DB.prepare(`SELECT ${cols.join(", ")} FROM attendance ORDER BY id`).all();
                                                            const body = [cols.join(","), ...results.map((r) => cols.map((c) => csvCell(r[c])).join(","))].join("\r\n") + "\r\n";
                                                            return new Response(body, { headers: { "Content-Type": "text/csv; charset=utf-8", "Cache-Control": "no-store" } });
                                                          }

                                                          if (path === "/admin/page" && request.method === "PUT") {
                                                            const body = await request.json().catch(() => null);
                                                            if (!body || typeof body !== "object") return new Response("expected JSON", { status: 400 });
                                                            const value = JSON.stringify({
                                                              heading: String(body.heading ?? "").slice(0, 300),
                                                                                         message: String(body.message ?? "").slice(0, 5000),
                                                                                         prompt: String(body.prompt ?? "").slice(0, 1000),
                                                                                         button: String(body.button ?? "").slice(0, 100),
                                                            });
                                                            await env.DB.prepare("INSERT INTO settings (key, value) VALUES ('page', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value")
                                                            .bind(value).run();
                                                            return new Response("ok");
                                                          }

                                                          if (path === "/admin/revoke" && request.method === "POST") {
                                                            const ids = (await request.text()).split(/\s+/).filter((s) => /^[0-9a-f]{6,64}$/.test(s));
                                                            if (ids.length) {
                                                              await env.DB.batch(ids.map((id) => env.DB.prepare("INSERT OR IGNORE INTO revoked (link_id) VALUES (?)").bind(id)));
                                                            }
                                                            return new Response(`revoked ${ids.length}`);
                                                          }

                                                          return new Response("", { status: 404 });
                                                        }

                                                        export default {
                                                          async fetch(request, env) {
                                                            const url = new URL(request.url);
                                                            IMG = { logo: env.LOGO || "", background: env.BACKGROUND || "" };

                                                            if (url.pathname === "/healthz") return new Response("ok");
                                                            if (url.pathname.startsWith("/admin/")) return admin(request, env, url.pathname);

                                                            const m = url.pathname.match(/^\/c\/([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)$/);
                                                            if (!m) return new Response("", { status: 404 });
                                                            const data = await verify(m[1], env);
                                                            if (!data) return new Response(notFoundPage(), { status: 404, headers: HTML_HEADERS });

                                                            if (request.method === "GET" || request.method === "HEAD") {
                                                              const [row, text] = await Promise.all([existingCheckin(env, data.i), pageText(env)]);
                                                              const tz = env.TZ_NAME;
                                                              const heading = fill(text.heading, data.n, row?.time_utc || new Date(), tz);
                                                              const message = row ? fill(text.message, data.n, row.time_utc, tz) : null;
                                                              return new Response(page(heading, message, text), { headers: HTML_HEADERS });
                                                            }

                                                            if (request.method === "POST") {
                                                              const [timeUtc, text] = await Promise.all([checkIn(env, request, data), pageText(env)]);
                                                              if ((request.headers.get("Accept") || "").startsWith("application/json")) {
                                                                return Response.json({ message: fill(text.message, data.n, timeUtc, env.TZ_NAME) });
                                                              }
                                                              return Response.redirect(`${url.origin}${url.pathname}`, 303);
                                                            }

                                                            return new Response("", { status: 405 });
                                                          },
                                                        };
