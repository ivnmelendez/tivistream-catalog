const GITHUB_RAW_REPO =
  "https://raw.githubusercontent.com/ivnmelendez/tivistream-catalog";
const GITHUB_RAW_MAIN = `${GITHUB_RAW_REPO}/main`;
const IMMUTABLE_TTL_SECONDS = 31536000; // 1 year
const SPORTS_TTL_SECONDS = 7200; // 2 hours edge cache (schedule rarely changes; apps compute LIVE/Finished locally)
const VERSIONED_PATH_RE = /^\/g\/([0-9a-f]{7,40})\/(.+\.json)$/i;

interface Env {
  SPORTSDB_API_KEY?: string;
}

interface SportsDbRawEvent {
  idEvent?: string;
  strEvent?: string;
  strHomeTeam?: string | null;
  strAwayTeam?: string | null;
  strSport?: string | null;
  strLeague?: string | null;
  idLeague?: string | null;
  dateEvent?: string | null;
  strTime?: string | null;
  strTimestamp?: string | null;
  strThumb?: string | null;
  strBanner?: string | null;
  strSquare?: string | null;
  strHomeTeamBadge?: string | null;
  strAwayTeamBadge?: string | null;
  intHomeScore?: string | number | null;
  intAwayScore?: string | number | null;
  strStatus?: string | null;
  strProgress?: string | null;
}

interface NormalizedSportsEvent {
  id: string;
  event: string;
  home: string;
  away: string;
  sport: string;
  league: string;
  leagueId: string;
  date: string;
  time: string;
  timestamp: string;
  thumb: string;
  homeBadge: string;
  awayBadge: string;
  homeScore: string | null;
  awayScore: string | null;
  status: string;
  isLive: boolean;
  durationMinutes?: number;
  pinned?: boolean;
}

interface SportsEventOverride {
  thumb?: string;
  durationMinutes?: number;
  forceLive?: boolean;
  event?: string;
  league?: string;
}

interface SportsOverridesFile {
  hiddenIds?: string[];
  pinnedIds?: string[];
  overrides?: Record<string, SportsEventOverride>;
  customEvents?: Partial<NormalizedSportsEvent>[];
}

function formatUtcDate(date: Date): string {
  const y = date.getUTCFullYear();
  const m = String(date.getUTCMonth() + 1).padStart(2, "0");
  const d = String(date.getUTCDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

function cleanStr(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function cleanScore(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  const s = String(value).trim();
  return s.length > 0 && s !== "null" ? s : null;
}

function isLiveStatus(status: string): boolean {
  const s = status.trim().toLowerCase();
  if (!s) return false;
  if (
    s === "ns" ||
    s === "not started" ||
    s === "ft" ||
    s === "aet" ||
    s === "pen" ||
    s === "finished" ||
    s === "match finished" ||
    s === "postponed" ||
    s === "pst" ||
    s === "cancelled" ||
    s === "canc" ||
    s === "abd" ||
    s === "tbd"
  ) {
    return false;
  }
  return (
    s === "ht" ||
    s === "live" ||
    s === "in play" ||
    s.includes("1h") ||
    s.includes("2h") ||
    s.includes("q1") ||
    s.includes("q2") ||
    s.includes("q3") ||
    s.includes("q4") ||
    s.includes("ot") ||
    s.includes("period") ||
    s.includes("inning") ||
    s.includes("half") ||
    /^\d+('|\+)?$/.test(s)
  );
}

async function fetchEventsForDate(apiKey: string, dateStr: string): Promise<SportsDbRawEvent[]> {
  const endpoint = `https://www.thesportsdb.com/api/v1/json/${encodeURIComponent(apiKey)}/eventsday.php?d=${encodeURIComponent(dateStr)}`;
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      const res = await fetch(endpoint, { headers: { Accept: "application/json" } });
      if (res.ok) {
        const data = (await res.json()) as { events?: SportsDbRawEvent[] | null };
        return Array.isArray(data?.events) ? data.events : [];
      }
      if (attempt === 0 && (res.status === 429 || res.status >= 500)) {
        await new Promise((r) => setTimeout(r, 350));
        continue;
      }
      return [];
    } catch {
      if (attempt === 0) {
        await new Promise((r) => setTimeout(r, 350));
        continue;
      }
      return [];
    }
  }
  return [];
}

async function fetchLivescoresV2(apiKey: string): Promise<SportsDbRawEvent[]> {
  if (!apiKey || apiKey === "123") return [];
  try {
    const res = await fetch("https://www.thesportsdb.com/api/v2/json/livescore/all", {
      headers: {
        Accept: "application/json",
        "X-API-KEY": apiKey,
      },
    });
    if (!res.ok) return [];
    const data = (await res.json()) as {
      livescore?: SportsDbRawEvent[] | null;
      events?: SportsDbRawEvent[] | null;
    };
    if (Array.isArray(data?.livescore)) return data.livescore;
    if (Array.isArray(data?.events)) return data.events;
    return [];
  } catch {
    return [];
  }
}

async function fetchSportsOverrides(bypassCache: boolean): Promise<SportsOverridesFile> {
  try {
    const url = bypassCache
      ? `${GITHUB_RAW_MAIN}/sports_overrides.json?t=${Date.now()}`
      : `${GITHUB_RAW_MAIN}/sports_overrides.json`;
    const res = await fetch(url, {
      headers: { Accept: "application/json" },
      cf: bypassCache
        ? { cacheTtl: 0, cacheEverything: false }
        : { cacheTtl: 60, cacheEverything: true },
    });
    if (!res.ok) return {};
    const parsed = (await res.json()) as SportsOverridesFile;
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

async function handleSportsToday(
  request: Request,
  env: Env,
  ctx: ExecutionContext
): Promise<Response> {
  const url = new URL(request.url);
  const bypassCache = url.searchParams.get("refresh") === "1";
  const cacheKey = new Request(`${url.origin}/sports/today.json`, { method: "GET" });
  const cache = caches.default;
  if (!bypassCache) {
    const cached = await cache.match(cacheKey);
    if (cached) {
      return cached;
    }
  }

  const apiKey = cleanStr(env?.SPORTSDB_API_KEY) || "123";
  const now = new Date();
  const yesterday = new Date(now.getTime() - 24 * 60 * 60 * 1000);
  const tomorrow = new Date(now.getTime() + 24 * 60 * 60 * 1000);
  const dates = [formatUtcDate(yesterday), formatUtcDate(now), formatUtcDate(tomorrow)];

  const [prevEvents, todayEvents, nextEvents, overridesFile] = await Promise.all([
    fetchEventsForDate(apiKey, dates[0]),
    fetchEventsForDate(apiKey, dates[1]),
    fetchEventsForDate(apiKey, dates[2]),
    fetchSportsOverrides(bypassCache),
  ]);

  const byId = new Map<string, NormalizedSportsEvent>();
  const allRaw = [...prevEvents, ...todayEvents, ...nextEvents];

  for (const raw of allRaw) {
    const id = cleanStr(raw.idEvent);
    const eventName = cleanStr(raw.strEvent);
    if (!id || !eventName) continue;

    const home = cleanStr(raw.strHomeTeam);
    const away = cleanStr(raw.strAwayTeam);
    const sport = cleanStr(raw.strSport);
    const league = cleanStr(raw.strLeague);
    const leagueId = cleanStr(raw.idLeague);
    const date = cleanStr(raw.dateEvent);
    const time = cleanStr(raw.strTime);
    const timestamp = cleanStr(raw.strTimestamp);
    const thumb = cleanStr(raw.strThumb || raw.strBanner);
    const homeBadge = cleanStr(raw.strHomeTeamBadge);
    const awayBadge = cleanStr(raw.strAwayTeamBadge);
    const rawStatus = cleanStr(raw.strProgress || raw.strStatus);
    const homeScore = cleanScore(raw.intHomeScore);
    const awayScore = cleanScore(raw.intAwayScore);
    const isLive = isLiveStatus(rawStatus);

    const existing = byId.get(id);
    if (!existing) {
      byId.set(id, {
        id,
        event: eventName,
        home,
        away,
        sport,
        league,
        leagueId,
        date,
        time,
        timestamp,
        thumb,
        homeBadge,
        awayBadge,
        homeScore,
        awayScore,
        status: rawStatus,
        isLive,
      });
    } else {
      // Merge richer fields if a second entry has artwork or live score
      byId.set(id, {
        ...existing,
        home: existing.home || home,
        away: existing.away || away,
        thumb: existing.thumb || thumb,
        homeBadge: existing.homeBadge || homeBadge,
        awayBadge: existing.awayBadge || awayBadge,
        homeScore: homeScore ?? existing.homeScore,
        awayScore: awayScore ?? existing.awayScore,
        status: rawStatus || existing.status,
        isLive: existing.isLive || isLive,
      });
    }
  }

  // Merge manual overrides from `sports_overrides.json`
  const hiddenSet = new Set(
    Array.isArray(overridesFile.hiddenIds)
      ? overridesFile.hiddenIds.map((x) => cleanStr(x)).filter(Boolean)
      : []
  );
  const pinnedList = Array.isArray(overridesFile.pinnedIds)
    ? overridesFile.pinnedIds.map((x) => cleanStr(x)).filter(Boolean)
    : [];
  const pinnedRank = new Map<string, number>();
  pinnedList.forEach((id, idx) => pinnedRank.set(id, idx));
  const perEventOverrides =
    overridesFile.overrides && typeof overridesFile.overrides === "object"
      ? overridesFile.overrides
      : {};

  // Inject manual custom events
  if (Array.isArray(overridesFile.customEvents)) {
    for (const ce of overridesFile.customEvents) {
      const id = cleanStr(ce?.id);
      const eventName = cleanStr(ce?.event);
      if (!id || !eventName || hiddenSet.has(id)) continue;
      const duration =
        typeof ce?.durationMinutes === "number" && ce.durationMinutes > 0
          ? Math.round(ce.durationMinutes)
          : undefined;
      byId.set(id, {
        id,
        event: eventName,
        home: cleanStr(ce?.home),
        away: cleanStr(ce?.away),
        sport: cleanStr(ce?.sport) || "Soccer",
        league: cleanStr(ce?.league),
        leagueId: cleanStr(ce?.leagueId),
        date: cleanStr(ce?.date),
        time: cleanStr(ce?.time),
        timestamp: cleanStr(ce?.timestamp),
        thumb: cleanStr(ce?.thumb),
        homeBadge: cleanStr(ce?.homeBadge),
        awayBadge: cleanStr(ce?.awayBadge),
        homeScore: cleanScore(ce?.homeScore),
        awayScore: cleanScore(ce?.awayScore),
        status: cleanStr(ce?.status),
        isLive: Boolean(ce?.isLive),
        ...(duration ? { durationMinutes: duration } : {}),
        ...(ce?.pinned || pinnedRank.has(id) ? { pinned: true } : {}),
      });
    }
  }

  const events: NormalizedSportsEvent[] = [];
  for (const [id, ev] of byId.entries()) {
    if (hiddenSet.has(id)) continue;
    const ov = perEventOverrides[id];
    const isPinned = Boolean(ev.pinned) || pinnedRank.has(id);
    if (ov || isPinned) {
      const merged: NormalizedSportsEvent = {
        ...ev,
        event: cleanStr(ov?.event) || ev.event,
        league: cleanStr(ov?.league) || ev.league,
        thumb: cleanStr(ov?.thumb) || ev.thumb,
        ...(typeof ov?.durationMinutes === "number" && ov.durationMinutes > 0
          ? { durationMinutes: Math.round(ov.durationMinutes) }
          : {}),
        ...(ov?.forceLive ? { isLive: true, status: ev.status || "LIVE" } : {}),
        ...(isPinned ? { pinned: true } : {}),
      };
      events.push(merged);
    } else {
      events.push(ev);
    }
  }

  // Float pinned events to the top in the exact pinnedIds order
  events.sort((a, b) => {
    const ra = a.pinned ? (pinnedRank.get(a.id) ?? 9999) : Number.MAX_SAFE_INTEGER;
    const rb = b.pinned ? (pinnedRank.get(b.id) ?? 9999) : Number.MAX_SAFE_INTEGER;
    return ra - rb;
  });

  const payload = JSON.stringify({
    generatedAt: now.toISOString(),
    dates,
    count: events.length,
    events,
  });

  const responseCacheControl =
    events.length > 0 && !bypassCache
      ? `public, max-age=${SPORTS_TTL_SECONDS}, s-maxage=${SPORTS_TTL_SECONDS}`
      : "no-store";

  const response = new Response(payload, {
    status: 200,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": responseCacheControl,
      "Access-Control-Allow-Origin": "*",
      "X-Catalog-Source": "tivistream-sports-cdn",
    },
  });

  // Never poison the shared edge cache with an empty 0-event response from a transient upstream blip
  if (events.length > 0) {
    const cacheable = new Response(payload, {
      status: 200,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": `public, max-age=${SPORTS_TTL_SECONDS}, s-maxage=${SPORTS_TTL_SECONDS}`,
        "Access-Control-Allow-Origin": "*",
        "X-Catalog-Source": "tivistream-sports-cdn",
      },
    });
    ctx.waitUntil(cache.put(cacheKey, cacheable));
  }
  return response;
}

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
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

    if (pathname === "/sports/today.json") {
      return handleSportsToday(request, env, ctx);
    }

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
