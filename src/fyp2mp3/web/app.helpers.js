/* fyp2mp3 — pure frontend helpers (no DOM, no G6 references).
 *
 * Everything here is a side-effect-free function so it can be unit-tested
 * directly (see tests/web_helpers.mjs). app.js keeps the stateful parts.
 */
'use strict';

/* Clamp a displayed text line to at most `limit` symbols (default 24): long
 * text becomes the first (limit-4) chars + " ..." (a space + three dots). */
function clampLine(text, limit = 24) {
  const s = text || '';
  if (s.length <= limit) return s;
  return s.slice(0, limit - 4) + ' ...';
}

/* Split a backend artist string ("Main Artist feat. Featured") into the primary
 * artist and the featured-artist suffix, so the node can render the primary in
 * bold and the featured credits in regular weight. */
function splitArtistDisplay(artist) {
  const s = artist || '';
  const m = s.match(/^(.*?)\s+(feat\.|ft\.|featuring)\s+(.+)$/i);
  if (m) return { main: m[1] || s, feat: `${m[2]} ${m[3]}` };
  return { main: s, feat: '' };
}

/* G6 v5 events carry `client` / `viewport` as an {x, y} point object (Er), not
 * an array — reading [0]/[1] off them yields undefined and silently breaks every
 * movement check. Normalize either shape to a plain [x, y]. */
function eventPoint(c) {
  if (!c) return [0, 0];
  if (Array.isArray(c)) return [c[0] || 0, c[1] || 0];
  return [c.x || 0, c.y || 0];
}

/* Strict clipboard format for title/artist clicks:
 *   "{Main Artist} feat. {Featured Artist} - {Track Title}"  (features present)
 *   "{Main Artist} - {Track Title}"                          (no features)
 * The backend stores "Main feat. Ft."-style artist strings; rebuild via
 * splitArtistDisplay and normalize ANY feature marker (feat./ft./featuring/f.)
 * down to "feat." so the copied text is always the same shape. */
function formatTrackCopy(d) {
  const title = d.title || d.label || d.trackId;
  const s = (d.artist || '').trim();
  if (!s) return title || d.trackId;
  const { main, feat } = splitArtistDisplay(s);
  const featName = (feat || '')
    .replace(/^(?:feat\.?|ft\.?|featuring|f\.?)\s*/i, '').trim();
  const m = main || s;
  return featName
    ? `${m} feat. ${featName} - ${title}`.trim()
    : `${m} - ${title}`.trim();
}

/* Escape a string for safe innerHTML interpolation. */
function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;',
              "'": '&#39;' }[c]));
}

/* Rank the nodes of the CURRENT graph against a free-text query (Ctrl+F
 * finder). Pure: takes an array of node-like records and returns the matching
 * matches ordered best-first. No result cap by default (pass a positive
 * `limit` to cap); the overlay shows only the first ~5 rows visibly and makes
 * the rest reachable by scrolling.
 *
 * Scoring (higher wins, deterministic on ties by original order):
 *   - exact title/artist/id/trackId match                  -> 100
 *   - any of those starts with the query                   ->  70
 *   - any of those contains the query                      ->  50
 *   - the artist name is contained inside the query        ->  35
 *   - every query word appears somewhere (any order)       ->  25
 * No match -> excluded. Whitespace-only/empty query -> [].
 */
function searchGraphNodes(records, query, limit = 0) {
  const q = String(query == null ? '' : query).trim().toLowerCase();
  if (!q) return [];
  const tokens = q.split(/\s+/).filter(Boolean);
  const out = [];
  for (const rec of (records || [])) {
    const d = (rec && rec.data) ? rec.data : (rec || {});
    const id = String(rec && rec.id != null ? rec.id : (d.trackId || '')).toLowerCase();
    const title = String(d.title || d.label || '').toLowerCase();
    const artist = String(d.artist || '').toLowerCase();
    const trackId = String(d.trackId || '').toLowerCase();
    const fields = [title, artist, trackId].filter(Boolean);
    const all = fields.concat(id ? [id] : []);
    if (!all.length) continue;
    let score = 0;
    if (all.some((f) => f === q)) score = 100;
    else if (all.some((f) => f.startsWith(q))) score = 70;
    else if (all.some((f) => f.includes(q))) score = 50;
    else if (artist && q.includes(artist)) score = 35;
    else if (tokens.length > 1
             && tokens.every((t) => all.some((f) => f.includes(t)))) {
      // Out-of-order multi-word match (e.g. "artist title" vs title/artist).
      score = 25;
    }
    if (score > 0) out.push({ record: rec, score, index: out.length });
  }
  out.sort((a, b) => b.score - a.score || a.index - b.index);
  const lim = Number(limit) > 0 ? Math.floor(Number(limit)) : 0;
  return (lim ? out.slice(0, lim) : out).map((x) => x.record);
}

/* Level-of-detail tier for the graph canvas at a given zoom level.
 * 0 = minimal (key card + state-colour bulb only — labels/artwork hidden),
 * 1 = medium (adds artwork + the track title, centred vertically),
 * 2 = full detail (artwork + title + artist, no track id).
 * `thresholds` is optional (`{ full, medium }` zoom cut-offs) so the Settings
 * modal can tune when each tier switches; invalid/missing values fall back
 * to the defaults. Pure so the thresholds are unit-testable. */
function lodTierForZoom(zoom, thresholds) {
  if (zoom == null || zoom === '') return 2;
  const z = Number(zoom);
  if (!Number.isFinite(z)) return 2;
  const t = thresholds || {};
  const fullRaw = Number(t.full);
  const mediumRaw = Number(t.medium);
  const full = Number.isFinite(fullRaw) && fullRaw > 0 ? fullRaw : 0.68;
  const mediumRawOk = Number.isFinite(mediumRaw) && mediumRaw > 0
    ? mediumRaw : 0.24;
  // Keep the medium band sane if the two settings cross over.
  const medium = Math.min(mediumRawOk, full);
  if (z >= full) return 2;
  if (z >= medium) return 1;
  return 0;
}

/* Can a pending Settings edit be handed to the backend right now?
 *
 * A numeric control whose box the user has CLEARED is mid-edit, not a value:
 * '' is not a number, so sending it would fail validation and slam the old
 * value back into the box before the user can retype. Such an edit stays
 * pending until the field is committed (blur / Enter / any modal close); a
 * box that is still empty at commit time silently reverts to the last saved
 * value. Text controls may legitimately be empty. Pure so the rule is
 * unit-testable. */
function settingEditReady(spec, raw) {
  if (!spec || spec.control !== 'number') return true;
  return !(raw == null || String(raw).trim() === '');
}

/* Human tip text for the Settings modal: the CURRENT effective inter-download
 * pause, e.g. "10s ±0.2s jitter → 9.8s..10.2s" / "off (tracks start back-to-
 * back)". Values come from the live settings `current` object so the tip
 * reflects unsaved/just-saved changes (the caller re-renders on save). */
function downloadDelayTip(current) {
  const c = current || {};
  const num = (v, d) => {
    const n = Number(v);
    return Number.isFinite(n) ? n : d;
  };
  const base = Math.max(0, Math.min(300, num(
    c.delay_between_downloads_seconds, 0)));
  const jitter = Math.max(0, Math.min(60, num(
    c.delay_between_downloads_jitter_seconds, 0.2)));
  if (base <= 0) {
    return 'Current delay: off — tracks start back-to-back '
      + '(only the per-request gate paces them).';
  }
  const lo = Math.max(0, base - jitter);
  const hi = base + jitter;
  if (jitter <= 0) {
    return `Current delay: exactly ${base}s between downloads (no jitter).`;
  }
  const fmt = (v) => (Number.isInteger(v) ? String(v)
    : v.toFixed(2).replace(/0+$/, '').replace(/\.$/, ''));
  return `Current delay: ${fmt(base)}s ±${fmt(jitter)}s jitter → each pause `
    + `is drawn from ${fmt(lo)}s..${fmt(hi)}s (never the exact number).`;
}

/* Bounded LRU cache (Map insertion order). Used for baked max-detail card
 * bitmaps and pre-scaled artwork: get() refreshes recency, set() evicts the
 * oldest entries when either the entry count or total weight exceeds the cap.
 * Pure JS (no DOM) so the eviction/invalidation contract is unit-testable. */
class LruCache {
  constructor({ maxEntries = 256, maxWeight = 0 } = {}) {
    this.maxEntries = Math.max(1, Number(maxEntries) || 1);
    this.maxWeight = Math.max(0, Number(maxWeight) || 0);
    this.map = new Map();
    this.totalWeight = 0;
  }
  get size() { return this.map.size; }
  has(key) { return this.map.has(key); }
  get(key) {
    const e = this.map.get(key);
    if (!e) return undefined;
    // refresh recency
    this.map.delete(key);
    this.map.set(key, e);
    return e.value;
  }
  peek(key) {
    const e = this.map.get(key);
    return e ? e.value : undefined;
  }
  set(key, value, weight = 1) {
    const w = Math.max(0, Number(weight) || 0);
    if (this.map.has(key)) {
      this.totalWeight -= this.map.get(key).weight;
      this.map.delete(key);
    }
    this.map.set(key, { value, weight: w });
    this.totalWeight += w;
    this._evict();
    return value;
  }
  delete(key) {
    const e = this.map.get(key);
    if (!e) return false;
    this.totalWeight -= e.weight;
    this.map.delete(key);
    return true;
  }
  clear() {
    this.map.clear();
    this.totalWeight = 0;
  }
  keys() { return [...this.map.keys()]; }
  _evict() {
    while (this.map.size > this.maxEntries
           || (this.maxWeight > 0 && this.totalWeight > this.maxWeight)) {
      if (!this.map.size) break;
      const oldestKey = this.map.keys().next().value;
      const oldest = this.map.get(oldestKey);
      this.totalWeight -= oldest.weight;
      this.map.delete(oldestKey);
    }
  }
}

/* Deterministic cache key for a baked max-detail node card. Every visual input
 * that changes the static card appearance must be part of the key; order is
 * fixed so equal states always hash to the same string. */
function cardCacheKey(visual) {
  const v = visual || {};
  const parts = [
    ['id', v.id],
    ['title', v.title],
    ['artist', v.artist],
    ['state', v.state],
    ['downloaded', v.downloaded ? 1 : 0],
    ['blacklisted', v.blacklisted ? 1 : 0],
    ['selected', v.selected ? 1 : 0],
    ['linked', v.linked ? 1 : 0],
    ['multi', v.multi ? 1 : 0],
    ['queued', v.queued ? 1 : 0],
    ['dim', v.dim ? 1 : 0],
    ['artworkUrl', v.artworkUrl || ''],
    ['artworkRev', v.artworkRev || 0],
    ['artworkReady', v.artworkReady ? 1 : 0],
    ['scale', v.scale || 0],
  ];
  return parts.map(([k, val]) => `${k}=${val == null ? '' : String(val)}`).join('|');
}

/* Memoized text measurement + ellipsis truncation. `measure(text, font)`
 * returns the pixel width; widths and fitted strings are cached so bake passes
 * (or repeated hover/selection redraws with unchanged text) never re-measure
 * the same string. */
function createTextTruncator(measure) {
  const widths = new Map();
  const fits = new Map();
  const MAX_CACHE = 4096;
  const width = (text, font) => {
    const t = text == null ? '' : String(text);
    const k = `${font}\u0000${t}`;
    if (widths.has(k)) return widths.get(k);
    let w = 0;
    try { w = Number(measure ? measure(t, font) : 0) || 0; } catch { w = 0; }
    if (widths.size >= MAX_CACHE) widths.clear();
    widths.set(k, w);
    return w;
  };
  const fit = (text, font, maxWidth, ellipsis = '…') => {
    const t = text == null ? '' : String(text);
    const max = Number(maxWidth);
    const k = `${font}\u0000${max}\u0000${ellipsis}\u0000${t}`;
    if (fits.has(k)) return fits.get(k);
    let out = t;
    if (Number.isFinite(max) && max > 0 && width(t, font) > max) {
      // Binary search the longest prefix + ellipsis that fits.
      const ellW = width(ellipsis, font);
      if (ellW > max) {
        out = '';
      } else {
        let lo = 0, hi = t.length;
        while (lo < hi) {
          const mid = Math.ceil((lo + hi) / 2);
          if (width(t.slice(0, mid), font) + ellW <= max) lo = mid;
          else hi = mid - 1;
        }
        out = t.slice(0, lo) + ellipsis;
      }
    }
    if (fits.size >= MAX_CACHE) fits.clear();
    fits.set(k, out);
    return out;
  };
  return {
    width, fit,
    clear: () => { widths.clear(); fits.clear(); },
    size: () => widths.size + fits.size,
  };
}

/* Axis-aligned rectangle intersection (used by viewport frustum culling).
 * Rectangles are { x0, y0, x1, y1 } in world coordinates. */
function rectsIntersect(a, b) {
  if (!a || !b) return false;
  return a.x0 <= b.x1 && a.x1 >= b.x0 && a.y0 <= b.y1 && a.y1 >= b.y0;
}

/* Human byte size for the in-app file picker's rows ("512 B", "1.2 KB",
 * "3.4 MB"). Invalid/negative input renders nothing. Pure so the picker's
 * labels are unit-testable. */
function formatFileSize(bytes) {
  if (bytes == null || bytes === '') return '';
  const n = Number(bytes);
  if (!Number.isFinite(n) || n < 0) return '';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(n < 10240 ? 1 : 0)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}
