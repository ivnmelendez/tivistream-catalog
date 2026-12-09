const GITHUB_RAW_BASE =
  "https://raw.githubusercontent.com/ivnmelendez/tivistream-catalog/main";

export default {
  async fetch(request: Request, _env: unknown, ctx: ExecutionContext): Promise<Response> {
    if (request.method === "OPTIONS") {
      return new Response(null, {
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
          "Access-Control-Max-Age": "86400",
        },
      });
    }

    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method Not Allowed", { status: 405 });
    }

    const url = new URL(request.url);
    const pathname = url.pathname === "/" ? "/index.json" : url.pathname;

    // Only allow clean JSON paths from the catalog repo
    if (!pathname.endsWith(".json") || pathname.includes("..")) {
      return new Response("Not Found", { status: 404 });
    }

    // Normalize cache key (ignore ?t=... cache-busters so edge cache hit rate stays ~100%)
    const cacheKey = new Request(`${url.origin}${pathname}`, { method: "GET" });
    const cache = caches.default;
    const ifNoneMatch = request.headers.get("if-none-match");
    const cached = await cache.match(cacheKey);
    if (cached) {
      const cachedEtag = cached.headers.get("etag");
      if (ifNoneMatch && cachedEtag && ifNoneMatch === cachedEtag) {
        return new Response(null, {
          status: 304,
          headers: {
            "ETag": cachedEtag,
            "Cache-Control": cached.headers.get("cache-control") || "public, max-age=300",
            "Access-Control-Allow-Origin": "*",
            "X-Catalog-Source": "tivistream-catalog-cdn",
          },
        });
      }
      return cached;
    }

    const isRowFile = pathname.startsWith("/rows/");
    const ttlSeconds = isRowFile ? 900 : 300; // 15 min for rows, 5 min for layouts/index
    const upstreamUrl = `${GITHUB_RAW_BASE}${pathname}`;

    const upstream = await fetch(upstreamUrl, {
      cf: {
        cacheEverything: true,
        cacheTtl: ttlSeconds,
      },
    });

    if (!upstream.ok) {
      return new Response("Not Found", { status: upstream.status });
    }

    const headers = new Headers();
    headers.set("Content-Type", "application/json; charset=utf-8");
    headers.set("Cache-Control", `public, max-age=${ttlSeconds}, s-maxage=${ttlSeconds}`);
    headers.set("Access-Control-Allow-Origin", "*");
    headers.set("X-Catalog-Source", "tivistream-catalog-cdn");
    const upstreamEtag = upstream.headers.get("etag");
    if (upstreamEtag) {
      headers.set("ETag", upstreamEtag);
    }

    const response = new Response(upstream.body, {
      status: 200,
      headers,
    });

    ctx.waitUntil(cache.put(cacheKey, response.clone()));
    if (ifNoneMatch && upstreamEtag && ifNoneMatch === upstreamEtag) {
      return new Response(null, { status: 304, headers });
    }
    return response;
  },
};
