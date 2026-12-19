const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type, Authorization",
};

const SLUG_RE = /^[a-z0-9][a-z0-9-_]{1,120}$/;
const BOT_UA_RE = /bot|crawl|spider|WhatsApp|facebookexternalhit|Facebot|Twitterbot|Slackbot|TelegramBot|Discordbot|HeadlessChrome/i;

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      ...CORS_HEADERS,
    },
  });
}

async function timingSafeTokenEqual(provided, expected) {
  if (!provided || !expected) return false;
  const enc = new TextEncoder();
  const [hashA, hashB] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(provided)),
    crypto.subtle.digest("SHA-256", enc.encode(expected)),
  ]);
  return crypto.subtle.timingSafeEqual(new Uint8Array(hashA), new Uint8Array(hashB));
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname.startsWith("/_api/") ? url.pathname.slice(5) : url.pathname;

    if (request.method === "OPTIONS" && (path === "/t" || path === "/stats" || path === "/reset" || path === "/health")) {
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }

    if (request.method === "GET" && path === "/health") {
      return jsonResponse({ status: "ok" }, 200);
    }

    if (path === "/t" && (request.method === "POST" || request.method === "GET")) {
      let slug = "";
      let event = "";

      if (request.method === "POST") {
        const contentLength = Number(request.headers.get("content-length") || 0);
        if (contentLength > 2048) {
          return jsonResponse({ error: "Payload too large" }, 413);
        }
        try {
          const text = await request.text();
          if (text.length > 2048) {
            return jsonResponse({ error: "Payload too large" }, 413);
          }
          const data = JSON.parse(text);
          slug = String(data.slug || "").trim().toLowerCase();
          event = String(data.event || "").trim().toLowerCase();
        } catch {
          return jsonResponse({ error: "Invalid JSON" }, 400);
        }
      } else {
        slug = String(url.searchParams.get("slug") || "").trim().toLowerCase();
        event = String(url.searchParams.get("event") || "").trim().toLowerCase();
      }

      if (!SLUG_RE.test(slug) || (event !== "view" && event !== "cta")) {
        return jsonResponse({ error: "Invalid slug or event" }, 400);
      }

      const ua = request.headers.get("user-agent") || "";
      if (BOT_UA_RE.test(ua)) {
        return new Response(null, { status: 204, headers: CORS_HEADERS });
      }

      const now = new Date().toISOString();
      const country = request.cf?.country || "";

      if (event === "view") {
        await env.DB.prepare(
          `INSERT INTO demo_stats (slug, views, cta_clicks, first_viewed_at, last_viewed_at, last_country)
           VALUES (?1, 1, 0, ?2, ?2, ?3)
           ON CONFLICT(slug) DO UPDATE SET
             views = demo_stats.views + 1,
             first_viewed_at = COALESCE(demo_stats.first_viewed_at, ?2),
             last_viewed_at = ?2,
             last_country = ?3`
        )
          .bind(slug, now, country)
          .run();
      } else {
        await env.DB.prepare(
          `INSERT INTO demo_stats (slug, views, cta_clicks, first_viewed_at, last_viewed_at, last_cta_at, last_country)
           VALUES (?1, 0, 1, ?2, ?2, ?2, ?3)
           ON CONFLICT(slug) DO UPDATE SET
             cta_clicks = demo_stats.cta_clicks + 1,
             last_cta_at = ?2,
             last_country = ?3`
        )
          .bind(slug, now, country)
          .run();
      }

      console.log(JSON.stringify({ type: "track", event, slug, country }));
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }

    if (request.method === "POST" && path === "/reset") {
      const auth = request.headers.get("authorization") || "";
      const token = auth.startsWith("Bearer ") ? auth.slice(7).trim() : "";
      const valid = await timingSafeTokenEqual(token, env.TRACKING_READ_KEY || "");
      if (!valid) {
        return jsonResponse({ error: "Unauthorized" }, 401);
      }
      let slug = "";
      try {
        const body = await request.json();
        slug = String(body.slug || "").trim().toLowerCase();
      } catch {}
      if (slug) {
        await env.DB.prepare("DELETE FROM demo_stats WHERE slug = ?1").bind(slug).run();
      } else {
        await env.DB.prepare("DELETE FROM demo_stats").run();
      }
      return jsonResponse({ status: "ok", reset: slug || "all" }, 200);
    }

    if (request.method === "GET" && path === "/stats") {
      const auth = request.headers.get("authorization") || "";
      const token = auth.startsWith("Bearer ") ? auth.slice(7).trim() : "";
      const valid = await timingSafeTokenEqual(token, env.TRACKING_READ_KEY || "");
      if (!valid) {
        return jsonResponse({ error: "Unauthorized" }, 401);
      }

      const { results } = await env.DB.prepare(
        `SELECT slug, views, cta_clicks, first_viewed_at, last_viewed_at, last_cta_at, last_country
         FROM demo_stats
         ORDER BY last_viewed_at DESC
         LIMIT 1000`
      ).all();

      const stats = {};
      for (const row of results || []) {
        stats[row.slug] = row;
      }
      return jsonResponse({ status: "ok", stats }, 200);
    }

    if (env.ASSETS) {
      return env.ASSETS.fetch(request);
    }
    return jsonResponse({ error: "Not found" }, 404);
  },
};
