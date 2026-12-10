const GITHUB_RAW_REPO =
  "https://raw.githubusercontent.com/ivnmelendez/tivistream-catalog";
const GITHUB_RAW_MAIN = `${GITHUB_RAW_REPO}/main`;
const IMMUTABLE_TTL_SECONDS = 31536000; // 1 year
const VERSIONED_PATH_RE = /^\/g\/([0-9a-f]{7,40})\/(.+\.json)$/i;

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

    const versionedMatch = VERSIONED_PATH_RE.exec(pathname);
    const isImmutable = versionedMatch !== null;

    // Normalize cache key (ignore ?t=... / ?kids=true query strings so edge cache hit rate stays ~100%)
    const cacheKey = new Request(`${url.origin}${pathname}`, { method: "GET" });
    const cache = caches.default;
    const ifNoneMatch = request.headers.get("if-none-match");
    const cached = await cache.match(cacheKey);
    if (cached) {
      if (!isImmutable) {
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
      }
      return cached;
    }

    let upstreamUrl: string;
    let ttlSeconds: number;
    let cacheControl: string;

    if (versionedMatch) {
      // Pin upstream fetch strictly to the requested git commit SHA so immutable responses never drift.
      const [, sha, relPath] = versionedMatch;
      upstreamUrl = `${GITHUB_RAW_REPO}/${sha}/${relPath}`;
      ttlSeconds = IMMUTABLE_TTL_SECONDS;
      cacheControl = `public, max-age=${IMMUTABLE_TTL_SECONDS}, immutable`;
    } else {
      // Legacy / unversioned paths (including /index.json and older client builds) stay on /main.
      const isRowFile = pathname.startsWith("/rows/");
      ttlSeconds = isRowFile ? 900 : 300;
      upstreamUrl = `${GITHUB_RAW_MAIN}${pathname}`;
      cacheControl = `public, max-age=${ttlSeconds}, s-maxage=${ttlSeconds}`;
    }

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
    headers.set("Cache-Control", cacheControl);
    headers.set("Access-Control-Allow-Origin", "*");
    headers.set("X-Catalog-Source", "tivistream-catalog-cdn");
    const upstreamEtag = upstream.headers.get("etag");
    if (!isImmutable && upstreamEtag) {
      headers.set("ETag", upstreamEtag);
    }

    const response = new Response(upstream.body, {
      status: 200,
      headers,
    });

    ctx.waitUntil(cache.put(cacheKey, response.clone()));
    if (!isImmutable && ifNoneMatch && upstreamEtag && ifNoneMatch === upstreamEtag) {
      return new Response(null, { status: 304, headers });
    }
    return response;
  },
};
