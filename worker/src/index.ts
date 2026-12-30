const GITHUB_RAW_REPO =
  "https://raw.githubusercontent.com/ivnmelendez/tivistream-catalog";
const GITHUB_RAW_MAIN = `${GITHUB_RAW_REPO}/main`;
const IMMUTABLE_TTL_SECONDS = 31536000; // 1 year
const SPORTS_EDGE_TTL_SECONDS = 900; // 15 min edge cache (keeps sports_overrides.json fresh while protecting KV reads)
const SPORTS_KV_TTL_SECONDS = 6 * 60 * 60; // 6 hours global KV cache (only ~4 TheSportsDB fetches/day worldwide)
const RATINGS_POSITIVE_TTL_SECONDS = 14 * 24 * 60 * 60; // 14 days
const RATINGS_NEGATIVE_TTL_SECONDS = 7 * 24 * 60 * 60; // 7 days
const RATINGS_INDEX_TTL_SECONDS = 6 * 60 * 60; // 6 hours edge cache for static ratings_index.json
const RATINGS_INDEX_MEM_TTL_MS = 15 * 60 * 1000; // 15 min in-isolate RAM cache
const RATINGS_MAX_BATCH = 50;
const VERSIONED_PATH_RE = /^\/g\/([0-9a-f]{7,40})\/(.+\.json)$/i;

interface RatingsKvNamespace {
  get(key: string, type: "json"): Promise<unknown>;
  put(key: string, value: string, options?: { expirationTtl?: number }): Promise<void>;
}

interface Env {
  SPORTSDB_API_KEY?: string;
  MDBLIST_API_KEY?: string;
  RATINGS_KV?: RatingsKvNamespace;
}

interface RatingEntry {
  rt?: number;
  aud?: number;
  imdb?: number;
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
  channels?: string[];
}

interface SportsEventOverride {
  thumb?: string;
  durationMinutes?: number;
  forceLive?: boolean;
  event?: string;
  league?: string;
  channels?: string[];
}

interface FollowingTargetConfig {
  id: string;
  type: "team" | "league";
  teamId?: string;
  leagueId?: string;
  name: string;
  sport?: string;
  badge?: string;
  banner?: string;
}

interface SportsOverridesFile {
  hiddenIds?: string[];
  pinnedIds?: string[];
  overrides?: Record<string, SportsEventOverride>;
  customEvents?: Partial<NormalizedSportsEvent>[];
  following?: FollowingTargetConfig[];
}

const DEFAULT_FOLLOWING_TARGETS: FollowingTargetConfig[] = [
  {
    id: "league-4350",
    type: "league",
    leagueId: "4350",
    name: "Liga MX",
    sport: "Soccer",
    badge: "https://r2.thesportsdb.com/images/media/league/badge/mav5rx1686157960.png",
  },
  {
    id: "league-4424",
    type: "league",
    leagueId: "4424",
    name: "MLB",
    sport: "Baseball",
    badge: "https://r2.thesportsdb.com/images/media/league/badge/c5r83j1521893739.png",
  },
  {
    id: "league-4391",
    type: "league",
    leagueId: "4391",
    name: "NFL",
    sport: "American Football",
    badge: "https://r2.thesportsdb.com/images/media/league/badge/0z0j131793688031.png",
  },
  {
    id: "league-4387",
    type: "league",
    leagueId: "4387",
    name: "NBA",
    sport: "Basketball",
    badge: "https://r2.thesportsdb.com/images/media/league/badge/frdjqy1536585083.png",
  },
  {
    id: "team-133738",
    type: "team",
    teamId: "133738",
    name: "Real Madrid",
    sport: "Soccer",
    badge: "https://r2.thesportsdb.com/images/media/team/badge/vwvwrw1473502969.png",
  },
  {
    id: "team-133739",
    type: "team",
    teamId: "133739",
    name: "Barcelona",
    sport: "Soccer",
    badge: "https://r2.thesportsdb.com/images/media/team/badge/wq9sir1639406443.png",
  },
  {
    id: "team-144766",
    type: "team",
    teamId: "144766",
    name: "Barcelona Femení",
    sport: "Soccer",
    badge: "https://r2.thesportsdb.com/images/media/team/badge/2we5kr1641409884.png",
  },
];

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
  const kvSportsKey = `sports:raw:${dates[1]}`;

  // Layer 1: Global KV cache for the raw TheSportsDB schedule (shared across all Cloudflare PoPs for 6h)
  let baseEvents: NormalizedSportsEvent[] | null = null;
  let sportsSource = "thesportsdb";
  if (!bypassCache && env.RATINGS_KV) {
    try {
      const cachedKv = (await env.RATINGS_KV.get(kvSportsKey, "json")) as {
        events?: NormalizedSportsEvent[];
      } | null;
      if (cachedKv && Array.isArray(cachedKv.events) && cachedKv.events.length > 0) {
        baseEvents = cachedKv.events;
        sportsSource = "kv-global-cache";
      }
    } catch {
      // Fall through to fresh TheSportsDB fetch
    }
  }

  const overridesPromise = fetchSportsOverrides(bypassCache);
  const byId = new Map<string, NormalizedSportsEvent>();

  if (baseEvents !== null) {
    for (const ev of baseEvents) {
      if (ev?.id) byId.set(ev.id, ev);
    }
  } else {
    const [prevEvents, todayEvents, nextEvents] = await Promise.all([
      fetchEventsForDate(apiKey, dates[0]),
      fetchEventsForDate(apiKey, dates[1]),
      fetchEventsForDate(apiKey, dates[2]),
    ]);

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

    // Persist non-empty schedule to global KV for 6 hours (~4 writes/day worldwide)
    if (byId.size > 0 && env.RATINGS_KV) {
      const kvPayload = JSON.stringify({
        fetchedAt: now.toISOString(),
        dates,
        events: Array.from(byId.values()),
      });
      ctx.waitUntil(
        env.RATINGS_KV.put(kvSportsKey, kvPayload, { expirationTtl: SPORTS_KV_TTL_SECONDS }).catch(() => {})
      );
    }
  }

  const overridesFile = await overridesPromise;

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
      const customChannels = Array.isArray(ce?.channels)
        ? ce.channels.map((c) => cleanStr(c)).filter(Boolean)
        : [];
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
        ...(customChannels.length > 0 ? { channels: customChannels } : {}),
      });
    }
  }

  const events: NormalizedSportsEvent[] = [];
  for (const [id, ev] of byId.entries()) {
    if (hiddenSet.has(id)) continue;
    const ov = perEventOverrides[id];
    const isPinned = Boolean(ev.pinned) || pinnedRank.has(id);
    if (ov || isPinned) {
      const ovChannels = Array.isArray(ov?.channels)
        ? ov.channels.map((c) => cleanStr(c)).filter(Boolean)
        : [];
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
        ...(ovChannels.length > 0 ? { channels: ovChannels } : {}),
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
      ? `public, max-age=${SPORTS_EDGE_TTL_SECONDS}, s-maxage=${SPORTS_EDGE_TTL_SECONDS}`
      : "no-store";

  const response = new Response(payload, {
    status: 200,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": responseCacheControl,
      "Access-Control-Allow-Origin": "*",
      "X-Catalog-Source": "tivistream-sports-cdn",
      "X-Sports-Origin": sportsSource,
    },
  });

  // Never poison the shared edge cache with an empty 0-event response from a transient upstream blip
  if (events.length > 0) {
    const cacheable = new Response(payload, {
      status: 200,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": `public, max-age=${SPORTS_EDGE_TTL_SECONDS}, s-maxage=${SPORTS_EDGE_TTL_SECONDS}`,
        "Access-Control-Allow-Origin": "*",
        "X-Catalog-Source": "tivistream-sports-cdn",
        "X-Sports-Origin": sportsSource,
      },
    });
    ctx.waitUntil(cache.put(cacheKey, cacheable));
  }
  return response;
}

function normalizeRatingMediaType(raw: unknown): "movie" | "show" | null {
  if (typeof raw !== "string") return null;
  const lower = raw.trim().toLowerCase();
  if (lower === "movie" || lower === "film") return "movie";
  if (lower === "show" || lower === "series" || lower === "tv" || lower === "tvshow") return "show";
  return null;
}

function parseRatingEntry(raw: unknown): RatingEntry | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  const entry: RatingEntry = {};
  if (typeof obj.rt === "number" && Number.isFinite(obj.rt) && obj.rt >= 1 && obj.rt <= 100) {
    entry.rt = Math.round(obj.rt);
  }
  if (typeof obj.aud === "number" && Number.isFinite(obj.aud) && obj.aud >= 1 && obj.aud <= 100) {
    entry.aud = Math.round(obj.aud);
  }
  if (typeof obj.imdb === "number" && Number.isFinite(obj.imdb) && obj.imdb > 0 && obj.imdb <= 10) {
    entry.imdb = Math.round(obj.imdb * 10) / 10;
  }
  return entry;
}

function hasAnyRating(entry: RatingEntry | null | undefined): boolean {
  return Boolean(entry && (entry.rt !== undefined || entry.aud !== undefined || entry.imdb !== undefined));
}

function parseMdbListItemRatings(item: Record<string, unknown>): RatingEntry {
  const entry: RatingEntry = {};
  const ratings = Array.isArray(item.ratings) ? item.ratings : [];
  for (const r of ratings) {
    if (!r || typeof r !== "object") continue;
    const rec = r as Record<string, unknown>;
    const src = typeof rec.source === "string" ? rec.source.toLowerCase() : "";
    const val = typeof rec.value === "number" ? rec.value : Number(rec.value);
    if (!Number.isFinite(val)) continue;
    if (src === "tomatoes") {
      const v = Math.round(val);
      if (v >= 1 && v <= 100) entry.rt = v;
    } else if (src === "popcorn" || src === "tomatoesaudience") {
      const v = Math.round(val);
      if (v >= 1 && v <= 100) entry.aud = v;
    } else if (src === "imdb") {
      const v = Math.round(val * 10) / 10;
      if (v > 0 && v <= 10) entry.imdb = v;
    }
  }
  return entry;
}

async function readCachedRating(
  env: Env,
  cache: Cache,
  type: "movie" | "show",
  tmdb: number
): Promise<RatingEntry | null> {
  const kvKey = `r:${type}:${tmdb}`;
  if (env.RATINGS_KV) {
    try {
      const val = await env.RATINGS_KV.get(kvKey, "json");
      if (val !== null && typeof val === "object") {
        return parseRatingEntry(val) ?? {};
      }
    } catch {
      // Fall through to edge cache
    }
  }
  try {
    const cacheReq = new Request(`https://ratings.cache.local/r/${type}/${tmdb}`, { method: "GET" });
    const cached = await cache.match(cacheReq);
    if (cached) {
      const parsed = await cached.json();
      return parseRatingEntry(parsed) ?? {};
    }
  } catch {
    // Cache miss
  }
  return null;
}

type CompactRatingsIndex = Record<string, [number | null, number | null, number | null]>;

let ratingsIndexMemCache: { data: CompactRatingsIndex; expiresAt: number } | null = null;

async function loadRatingsIndex(
  cache: Cache,
  ctx: ExecutionContext
): Promise<CompactRatingsIndex | null> {
  const now = Date.now();
  if (ratingsIndexMemCache && ratingsIndexMemCache.expiresAt > now) {
    return ratingsIndexMemCache.data;
  }

  const cacheReq = new Request("https://ratings.cache.local/ratings_index.json", { method: "GET" });
  try {
    const cached = await cache.match(cacheReq);
    if (cached) {
      const parsed = (await cached.json()) as CompactRatingsIndex;
      if (parsed && typeof parsed === "object") {
        ratingsIndexMemCache = { data: parsed, expiresAt: now + RATINGS_INDEX_MEM_TTL_MS };
        return parsed;
      }
    }
  } catch {
    // Cache miss
  }

  try {
    const res = await fetch(`${GITHUB_RAW_MAIN}/ratings_index.json`, {
      headers: { Accept: "application/json" },
      cf: { cacheEverything: true, cacheTtl: RATINGS_INDEX_TTL_SECONDS },
    });
    if (!res.ok) return null;
    const text = await res.text();
    const parsed = JSON.parse(text) as CompactRatingsIndex;
    if (!parsed || typeof parsed !== "object") return null;
    ratingsIndexMemCache = { data: parsed, expiresAt: now + RATINGS_INDEX_MEM_TTL_MS };
    const cacheable = new Response(text, {
      status: 200,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": `public, max-age=${RATINGS_INDEX_TTL_SECONDS}, s-maxage=${RATINGS_INDEX_TTL_SECONDS}`,
      },
    });
    ctx.waitUntil(cache.put(cacheReq, cacheable).catch(() => {}));
    return parsed;
  } catch {
    return null;
  }
}

function lookupRatingsIndex(
  index: CompactRatingsIndex | null,
  type: "movie" | "show",
  tmdb: number
): RatingEntry | null {
  if (!index) return null;
  const tuple = index[`${type === "show" ? "s" : "m"}:${tmdb}`];
  if (!Array.isArray(tuple)) return null;
  const entry: RatingEntry = {};
  const [rt, aud, imdb] = tuple;
  if (typeof rt === "number" && Number.isFinite(rt) && rt >= 1 && rt <= 100) {
    entry.rt = Math.round(rt);
  }
  if (typeof aud === "number" && Number.isFinite(aud) && aud >= 1 && aud <= 100) {
    entry.aud = Math.round(aud);
  }
  if (typeof imdb === "number" && Number.isFinite(imdb) && imdb > 0 && imdb <= 10) {
    entry.imdb = Math.round(imdb * 10) / 10;
  }
  return hasAnyRating(entry) ? entry : null;
}

async function writeCachedRating(
  env: Env,
  cache: Cache,
  type: "movie" | "show",
  tmdb: number,
  entry: RatingEntry
): Promise<void> {
  const isPositive = hasAnyRating(entry);
  const ttl = isPositive ? RATINGS_POSITIVE_TTL_SECONDS : RATINGS_NEGATIVE_TTL_SECONDS;
  const serialized = JSON.stringify(entry);
  const tasks: Promise<unknown>[] = [];

  // Only persist positive ratings to KV to preserve the 1,000 writes/day free-tier quota;
  // negative/empty entries live strictly in Cloudflare Edge Cache (free, unlimited writes).
  if (isPositive && env.RATINGS_KV) {
    tasks.push(
      env.RATINGS_KV.put(`r:${type}:${tmdb}`, serialized, { expirationTtl: ttl }).catch(() => {})
    );
  }
  const cacheReq = new Request(`https://ratings.cache.local/r/${type}/${tmdb}`, { method: "GET" });
  const cacheResp = new Response(serialized, {
    status: 200,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": `public, max-age=${ttl}, s-maxage=${ttl}`,
    },
  });
  tasks.push(cache.put(cacheReq, cacheResp).catch(() => {}));
  await Promise.all(tasks);
}

async function fetchMdbListBatch(
  apiKey: string,
  mediaType: "movie" | "show",
  tmdbIds: number[]
): Promise<{ ok: boolean; results: Map<number, RatingEntry> }> {
  const results = new Map<number, RatingEntry>();
  if (tmdbIds.length === 0) return { ok: true, results };

  const url = `https://api.mdblist.com/tmdb/${mediaType}?apikey=${encodeURIComponent(apiKey)}`;
  try {
    const res = await fetch(url, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        "User-Agent": "TiviStream-Ratings-Worker/1.0",
      },
      body: JSON.stringify({ ids: tmdbIds.map(String) }),
    });
    if (!res.ok) {
      return { ok: false, results };
    }
    const raw = await res.json();
    if (Array.isArray(raw)) {
      for (const item of raw) {
        if (!item || typeof item !== "object") continue;
        const obj = item as Record<string, unknown>;
        const idsObj = (obj.ids && typeof obj.ids === "object" ? obj.ids : {}) as Record<string, unknown>;
        const rawTmdb = idsObj.tmdb ?? obj.tmdbid;
        const tid = typeof rawTmdb === "number" ? rawTmdb : Number(rawTmdb);
        if (!Number.isInteger(tid) || tid <= 0) continue;
        results.set(tid, parseMdbListItemRatings(obj));
      }
    }
    return { ok: true, results };
  } catch {
    return { ok: false, results };
  }
}

async function handleRatingsBatch(
  request: Request,
  env: Env,
  ctx: ExecutionContext
): Promise<Response> {
  let body: unknown;
  try {
    body = await request.json();
  } catch {
    return new Response(JSON.stringify({ error: "Invalid JSON body" }), {
      status: 400,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Access-Control-Allow-Origin": "*",
      },
    });
  }

  const rawItems =
    body && typeof body === "object" && Array.isArray((body as Record<string, unknown>).items)
      ? ((body as Record<string, unknown>).items as unknown[])
      : [];

  const deduped: Array<{ type: "movie" | "show"; tmdb: number; key: string }> = [];
  const seen = new Set<string>();
  for (const raw of rawItems) {
    if (deduped.length >= RATINGS_MAX_BATCH) break;
    if (!raw || typeof raw !== "object") continue;
    const rec = raw as Record<string, unknown>;
    const type = normalizeRatingMediaType(rec.type);
    const tmdb = typeof rec.tmdb === "number" ? rec.tmdb : Number(rec.tmdb);
    if (!type || !Number.isInteger(tmdb) || tmdb <= 0) continue;
    const key = `${type}:${tmdb}`;
    if (seen.has(key)) continue;
    seen.add(key);
    deduped.push({ type, tmdb, key });
  }

  if (deduped.length === 0) {
    return new Response(JSON.stringify({ ratings: {} }), {
      status: 200,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
        "Access-Control-Allow-Origin": "*",
      },
    });
  }

  const cache = caches.default;
  const output: Record<string, RatingEntry> = {};
  let indexHits = 0;

  // Layer A: Static catalog ratings_index.json (in-RAM + edge cache, 0 KV reads & 0 KV writes).
  const ratingsIndex = await loadRatingsIndex(cache, ctx);
  const afterIndex: Array<{ type: "movie" | "show"; tmdb: number; key: string }> = [];
  for (const item of deduped) {
    const fromIndex = lookupRatingsIndex(ratingsIndex, item.type, item.tmdb);
    if (fromIndex) {
      output[item.key] = fromIndex;
      indexHits++;
    } else {
      afterIndex.push(item);
    }
  }

  // Layer B: KV + edge cache for titles outside the static catalog index.
  const cachedEntries =
    afterIndex.length > 0
      ? await Promise.all(afterIndex.map((item) => readCachedRating(env, cache, item.type, item.tmdb)))
      : [];

  const missingMovies: number[] = [];
  const missingShows: number[] = [];
  let cacheHits = 0;

  afterIndex.forEach((item, idx) => {
    const cached = cachedEntries[idx];
    if (cached !== null) {
      cacheHits++;
      if (hasAnyRating(cached)) {
        output[item.key] = cached;
      }
    } else if (item.type === "movie") {
      missingMovies.push(item.tmdb);
    } else {
      missingShows.push(item.tmdb);
    }
  });

  // Layer C: MDBList batch API for remaining misses.
  const apiKey = cleanStr(env?.MDBLIST_API_KEY);
  let fetchedCount = 0;

  if (apiKey && (missingMovies.length > 0 || missingShows.length > 0)) {
    const [movieRes, showRes] = await Promise.all([
      fetchMdbListBatch(apiKey, "movie", missingMovies),
      fetchMdbListBatch(apiKey, "show", missingShows),
    ]);

    const writeTasks: Promise<void>[] = [];
    if (movieRes.ok && missingMovies.length > 0) {
      for (const tid of missingMovies) {
        const entry = movieRes.results.get(tid) ?? {};
        if (hasAnyRating(entry)) {
          output[`movie:${tid}`] = entry;
          fetchedCount++;
        }
        writeTasks.push(writeCachedRating(env, cache, "movie", tid, entry));
      }
    }
    if (showRes.ok && missingShows.length > 0) {
      for (const tid of missingShows) {
        const entry = showRes.results.get(tid) ?? {};
        if (hasAnyRating(entry)) {
          output[`show:${tid}`] = entry;
          fetchedCount++;
        }
        writeTasks.push(writeCachedRating(env, cache, "show", tid, entry));
      }
    }
    if (writeTasks.length > 0) {
      ctx.waitUntil(Promise.all(writeTasks));
    }
  }

  return new Response(JSON.stringify({ ratings: output }), {
    status: 200,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      "Access-Control-Allow-Origin": "*",
      "X-Catalog-Source": "tivistream-ratings-cdn",
      "X-Ratings-Index-Hits": String(indexHits),
      "X-Ratings-Cache-Hits": String(cacheHits),
      "X-Ratings-Fetched": String(fetchedCount),
    },
  });
}

async function fetchJsonSafe(url: string): Promise<any> {
  try {
    const res = await fetch(url, {
      headers: {
        "Accept": "application/json",
        "User-Agent": "tivistream-catalog-cdn/1.0",
      },
    });
    if (!res.ok) return null;
    return await res.json();
  } catch {
    return null;
  }
}

async function handleSportsFollowing(
  request: Request,
  env: Env,
  ctx: ExecutionContext
): Promise<Response> {
  const url = new URL(request.url);
  const bypassCache = url.searchParams.get("refresh") === "1";
  const cacheKey = new Request(`${url.origin}/sports/following.json`, { method: "GET" });
  const cache = caches.default;

  if (!bypassCache) {
    const cached = await cache.match(cacheKey);
    if (cached) {
      const headers = new Headers(cached.headers);
      headers.set("X-Sports-Cache", "EDGE-HIT");
      return new Response(request.method === "HEAD" ? null : cached.body, {
        status: cached.status,
        headers,
      });
    }
  }

  const apiKey = (env.SPORTSDB_API_KEY || "123").trim() || "123";
  const overridesFile = await fetchSportsOverrides(bypassCache);
  const perEventOverrides =
    overridesFile.overrides && typeof overridesFile.overrides === "object"
      ? overridesFile.overrides
      : {};
  const targets =
    Array.isArray(overridesFile.following) && overridesFile.following.length > 0
      ? overridesFile.following
      : DEFAULT_FOLLOWING_TARGETS;

  const items = [];
  let totalEvents = 0;
  for (const target of targets) {
    let badge = cleanStr(target.badge);
    let banner = cleanStr(target.banner);
    let displayName = cleanStr(target.name);
    let rawEvents: any[] = [];

    if (target.type === "team" && target.teamId) {
      const tid = encodeURIComponent(target.teamId);
      if (!badge) {
        const teamData = await fetchJsonSafe(
          `https://www.thesportsdb.com/api/v1/json/${encodeURIComponent(apiKey)}/lookupteam.php?id=${tid}`
        );
        const t = Array.isArray(teamData?.teams) ? teamData.teams[0] : null;
        if (t) {
          badge = badge || cleanStr(t.strBadge) || cleanStr(t.strTeamBadge);
          banner = banner || cleanStr(t.strFanart1) || cleanStr(t.strBanner) || cleanStr(t.strStadiumThumb);
          displayName = displayName || cleanStr(t.strTeam);
        }
      }
      const nextData = await fetchJsonSafe(
        `https://www.thesportsdb.com/api/v1/json/${encodeURIComponent(apiKey)}/eventsnext.php?id=${tid}`
      );
      rawEvents = Array.isArray(nextData?.events) ? nextData.events : [];
    } else if (target.type === "league" && target.leagueId) {
      const lid = encodeURIComponent(target.leagueId);
      if (!badge) {
        const leagueData = await fetchJsonSafe(
          `https://www.thesportsdb.com/api/v1/json/${encodeURIComponent(apiKey)}/lookupleague.php?id=${lid}`
        );
        const l = Array.isArray(leagueData?.leagues) ? leagueData.leagues[0] : null;
        if (l) {
          badge = badge || cleanStr(l.strBadge) || cleanStr(l.strLogo);
          banner = banner || cleanStr(l.strFanart1) || cleanStr(l.strBanner) || cleanStr(l.strPoster);
          displayName = displayName || cleanStr(l.strLeague);
        }
      }
      const nextData = await fetchJsonSafe(
        `https://www.thesportsdb.com/api/v1/json/${encodeURIComponent(apiKey)}/eventsnextleague.php?id=${lid}`
      );
      rawEvents = Array.isArray(nextData?.events) ? nextData.events : [];
    }

    const cutoffMs = Date.now() + 21 * 24 * 60 * 60 * 1000;
    const events: NormalizedSportsEvent[] = [];
    for (const raw of rawEvents) {
      const id = cleanStr(raw?.idEvent);
      const eventName = cleanStr(raw?.strEvent);
      if (!id || !eventName) continue;
      const date = cleanStr(raw?.dateEvent);
      const time = cleanStr(raw?.strTime);
      const timestamp = cleanStr(raw?.strTimestamp) || (date && time ? `${date}T${time}Z` : "");
      if (target.type === "league" && date) {
        const evMs = Date.parse(timestamp || `${date}T00:00:00Z`);
        if (!Number.isNaN(evMs) && evMs > cutoffMs) continue;
      }
      const ov = perEventOverrides[id];
      const ovChannels = Array.isArray(ov?.channels)
        ? ov.channels.map((c: unknown) => cleanStr(c)).filter(Boolean)
        : [];
      events.push({
        id,
        event: cleanStr(ov?.event) || eventName,
        home: cleanStr(raw?.strHomeTeam),
        away: cleanStr(raw?.strAwayTeam),
        sport: cleanStr(raw?.strSport) || cleanStr(target.sport) || "Soccer",
        league: cleanStr(ov?.league) || cleanStr(raw?.strLeague),
        leagueId: cleanStr(raw?.idLeague),
        date,
        time,
        timestamp,
        thumb: cleanStr(ov?.thumb) || cleanStr(raw?.strThumb) || cleanStr(raw?.strBanner),
        homeBadge: cleanStr(raw?.strHomeTeamBadge),
        awayBadge: cleanStr(raw?.strAwayTeamBadge),
        homeScore: cleanScore(raw?.intHomeScore),
        awayScore: cleanScore(raw?.intAwayScore),
        status: cleanStr(raw?.strStatus),
        isLive: Boolean(ov?.forceLive),
        ...(ovChannels.length > 0 ? { channels: ovChannels } : {}),
      });
    }
    totalEvents += events.length;

    items.push({
      id: target.id,
      type: target.type,
      teamId: target.teamId || "",
      leagueId: target.leagueId || "",
      name: displayName || target.name,
      sport: target.sport || "Soccer",
      badge,
      banner,
      events,
    });
  }

  const payload = JSON.stringify({
    generatedAt: new Date().toISOString(),
    items,
  });

  const headers = new Headers({
    "Content-Type": "application/json; charset=utf-8",
    "Access-Control-Allow-Origin": "*",
    "Cache-Control": totalEvents > 0 ? "public, max-age=1800, s-maxage=1800" : "no-store",
    "X-Sports-Cache": "MISS",
  });

  const response = new Response(payload, { status: 200, headers });
  if (request.method === "GET" && totalEvents > 0) {
    ctx.waitUntil(cache.put(cacheKey, response.clone()));
  }
  return request.method === "HEAD" ? new Response(null, { status: 200, headers }) : response;
}

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    if (request.method === "OPTIONS") {
      return new Response(null, {
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Methods": "GET, POST, HEAD, OPTIONS",
          "Access-Control-Allow-Headers": "Content-Type",
          "Access-Control-Max-Age": "86400",
        },
      });
    }

    const url = new URL(request.url);
    const pathname = url.pathname === "/" ? "/index.json" : url.pathname;

    if (pathname === "/ratings" && request.method === "POST") {
      return handleRatingsBatch(request, env, ctx);
    }

    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method Not Allowed", { status: 405 });
    }

    if (pathname === "/sports/today.json") {
      return handleSportsToday(request, env, ctx);
    }

    if (pathname === "/sports/following.json") {
      return handleSportsFollowing(request, env, ctx);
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
