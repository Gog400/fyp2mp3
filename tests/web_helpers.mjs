/**
 * Unit tests for the pure frontend helpers in src/fyp2mp3/web/app.helpers.js.
 * Run via pytest (see test_web_helpers.py) — plain Node, no DOM, no G6.
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { createRequire } from 'node:module';

const here = dirname(fileURLToPath(import.meta.url));
const require_ = createRequire(import.meta.url);

// The helpers file is a plain script (no exports); evaluate it in this scope
// by appending a test-only export shim.
const file = join(here, '..', 'src', 'fyp2mp3', 'web', 'app.helpers.js');
const code = readFileSync(file, 'utf8') +
  `\n;module.exports = { clampLine, splitArtistDisplay, eventPoint,
                        formatTrackCopy, escapeHtml, searchGraphNodes,
                        downloadDelayTip, settingEditReady, lodTierForZoom, LruCache,
                        cardCacheKey, createTextTruncator, rectsIntersect,
                        formatFileSize };`;
const mod = { exports: {} };
// eslint-disable-next-line no-new-func
new Function('module', 'exports', code)(mod, mod.exports);

const {
  clampLine, splitArtistDisplay, eventPoint, formatTrackCopy, escapeHtml,
  searchGraphNodes, downloadDelayTip, settingEditReady, lodTierForZoom, LruCache,
  cardCacheKey, createTextTruncator, rectsIntersect, formatFileSize,
} = mod.exports;

let passed = 0;
let failed = 0;

function check(name, actual, expected) {
  const ok = JSON.stringify(actual) === JSON.stringify(expected);
  if (ok) { passed++; } else {
    failed++;
    console.error(`FAIL ${name}: got ${JSON.stringify(actual)}, `
                  + `expected ${JSON.stringify(expected)}`);
  }
}

// --- clampLine --------------------------------------------------------------
check('clamp short text untouched', clampLine('hi'), 'hi');
check('clamp at limit untouched', clampLine('x'.repeat(24)), 'x'.repeat(24));
check('clamp long text to 24 + ellipsis',
      clampLine('a'.repeat(30)), 'a'.repeat(20) + ' ...');
check('clamp null -> empty', clampLine(null), '');
check('clamp custom limit', clampLine('abcdef', 6), 'abcdef');
check('clamp over custom limit', clampLine('abcdefgh', 6), 'ab ...');

// --- splitArtistDisplay ------------------------------------------------------
check('split plain artist', splitArtistDisplay('Artist'),
      { main: 'Artist', feat: '' });
check('split feat artist',
      splitArtistDisplay('Main feat. Guest'),
      { main: 'Main', feat: 'feat. Guest' });
check('split ft artist',
      splitArtistDisplay('Main ft. Guest'),
      { main: 'Main', feat: 'ft. Guest' });
check('split featuring artist',
      splitArtistDisplay('Main featuring Guest'),
      { main: 'Main', feat: 'featuring Guest' });
check('empty artist', splitArtistDisplay(''), { main: '', feat: '' });
check('null artist', splitArtistDisplay(null), { main: '', feat: '' });

// --- eventPoint --------------------------------------------------------------
check('point object', eventPoint({ x: 3, y: 4 }), [3, 4]);
check('array form', eventPoint([3, 4]), [3, 4]);
check('null -> origin', eventPoint(null), [0, 0]);
check('array missing y', eventPoint([7]), [7, 0]);
check('object missing x', eventPoint({ y: 9 }), [0, 9]);

// --- formatTrackCopy ---------------------------------------------------------
check('copy with features',
      formatTrackCopy({ title: 'Song', artist: 'Main feat. Guest',
                        trackId: 'id123' }),
      'Main feat. Guest - Song');
check('copy without artist',
      formatTrackCopy({ title: 'Song', artist: '', trackId: 'id123' }),
      'Song');
check('copy no artist falls back to id',
      formatTrackCopy({ title: '', artist: '', trackId: 'id123' }),
      'id123');
check('copy normalizes ft. to feat.',
      formatTrackCopy({ title: 'Song', artist: 'Main ft. Guest',
                        trackId: 'id' }),
      'Main feat. Guest - Song');
check('copy plain artist',
      formatTrackCopy({ title: 'Song', artist: 'Solo', trackId: 'id' }),
      'Solo - Song');

// --- escapeHtml --------------------------------------------------------------
check('escape html special chars',
      escapeHtml(`<a href="x">&'`), '&lt;a href=&quot;x&quot;&gt;&amp;&#39;');
check('escape passes plain text through', escapeHtml('plain'), 'plain');
check('escape coerces numbers', escapeHtml(42), '42');

// --- searchGraphNodes --------------------------------------------------------
const nodes = [
  { id: 'AAA11111111', data: { title: 'Trap House', artist: 'Gucci Mane' } },
  { id: 'BBB22222222', data: { title: 'Addiction', artist: 'LONOWN' } },
  { id: 'CCC33333333', data: { title: 'Trap Queen', artist: 'Fetty Wap' } },
  { id: 'DDD44444444', data: { title: 'Release', artist: 'Inside My Mind' } },
  { id: 'EEE55555555', data: { title: 'Trap', artist: 'Someone' } },
  { id: 'FFF66666666', data: { title: 'Untitled', artist: 'Trap' } },
];
const ids = (arr) => arr.map((n) => n.id);
check('search empty query -> []', searchGraphNodes(nodes, ''), []);
check('search whitespace query -> []', searchGraphNodes(nodes, '   '), []);
check('search exact title ranks first',
      ids(searchGraphNodes(nodes, 'Trap'))[0], 'EEE55555555');
check('search prefix title sorted before substring',
      ids(searchGraphNodes(nodes, 'trap', 5))[0], 'EEE55555555');
check('search caps to limit 5',
      searchGraphNodes([...nodes, ...nodes.map((n, i) => (
        { id: `zzz${i}`, data: { title: 'Trap extra', artist: 'X' } }))],
        'trap', 5).length, 5);
check('search has no default cap (all matches returned)',
      searchGraphNodes(Array.from({ length: 12 }, (_, i) => (
        { id: `id${i}`, data: { title: `match ${i}`, artist: 'A' } })),
        'match').length, 12);
check('search explicit limit still caps',
      searchGraphNodes(Array.from({ length: 12 }, (_, i) => (
        { id: `id${i}`, data: { title: `match ${i}`, artist: 'A' } })),
        'match', 3).length, 3);
check('search limit 0 means unlimited',
      searchGraphNodes(Array.from({ length: 8 }, (_, i) => (
        { id: `id${i}`, data: { title: `foo ${i}`, artist: 'A' } })),
        'foo', 0).length, 8);
check('search artist match',
      ids(searchGraphNodes(nodes, 'LONOWN')), ['BBB22222222']);
check('search multiword out-of-order',
      ids(searchGraphNodes(nodes, 'house gucci')), ['AAA11111111']);
check('search id prefix',
      ids(searchGraphNodes(nodes, 'CCC')), ['CCC33333333']);
check('search no match -> []', searchGraphNodes(nodes, 'zzzznothing'), []);
check('search handles null records', searchGraphNodes(null, 'trap'), []);
check('search artist-contained-in-query',
      ids(searchGraphNodes([{ id: 'x', data: { title: 'Foo', artist: 'Trap' } }],
                           'trap foo')), ['x']);
check('search preserves label fallback',
      ids(searchGraphNodes([{ id: 'y', data: { label: 'Label Trap' } }],
                           'trap')), ['y']);

// --- lodTierForZoom ----------------------------------------------------------
check('lod tier high zoom full', lodTierForZoom(1), 2);
check('lod tier threshold 0.68 full', lodTierForZoom(0.68), 2);
check('lod tier just below 0.68 medium', lodTierForZoom(0.67), 1);
check('lod tier 0.5 medium', lodTierForZoom(0.5), 1);
check('lod tier default medium threshold 0.24', lodTierForZoom(0.24), 1);
check('lod tier just below default medium minimal', lodTierForZoom(0.23), 0);
check('lod tier tiny zoom minimal', lodTierForZoom(0.03), 0);
check('lod tier invalid zoom full', lodTierForZoom(NaN), 2);
check('lod tier null zoom full', lodTierForZoom(null), 2);
check('lod tier custom full threshold full',
      lodTierForZoom(0.5, { full: 0.5, medium: 0.2 }), 2);
check('lod tier custom full threshold below -> medium',
      lodTierForZoom(0.49, { full: 0.5, medium: 0.2 }), 1);
check('lod tier custom medium threshold medium',
      lodTierForZoom(0.2, { full: 0.5, medium: 0.2 }), 1);
check('lod tier custom medium threshold below -> minimal',
      lodTierForZoom(0.19, { full: 0.5, medium: 0.2 }), 0);
check('lod tier custom invalid thresholds fall back',
      lodTierForZoom(0.5, { full: '', medium: null }), 1);
check('lod tier medium >= full collapses band to full',
      lodTierForZoom(0.5, { full: 0.4, medium: 0.9 }), 2);

// --- downloadDelayTip --------------------------------------------------------
// --- settingEditReady --------------------------------------------------------
{
  const num = { control: 'number' };
  const text = { control: 'text' };
  check('empty numeric box is mid-edit (not ready)',
        settingEditReady(num, ''), false);
  check('whitespace-only numeric box is mid-edit (not ready)',
        settingEditReady(num, '   '), false);
  check('null numeric box is mid-edit (not ready)',
        settingEditReady(num, null), false);
  check('typed numeric box is ready', settingEditReady(num, '1.5'), true);
  check('zero numeric box is ready', settingEditReady(num, '0'), true);
  check('text box may be emptied', settingEditReady(text, ''), true);
  check('toggle is always ready', settingEditReady({ control: 'toggle' }, ''), true);
  check('missing schema entry is treated as text',
        settingEditReady(null, ''), true);
}

// --- downloadDelayTip --------------------------------------------------------
check('delay tip off when base 0',
      downloadDelayTip({ delay_between_downloads_seconds: 0,
                         delay_between_downloads_jitter_seconds: 0.2 })
        .includes('off'), true);
check('delay tip shows range for 10s ±0.2s',
      downloadDelayTip({ delay_between_downloads_seconds: 10,
                         delay_between_downloads_jitter_seconds: 0.2 })
        .includes('9.8s..10.2s'), true);
check('delay tip exact when jitter 0',
      downloadDelayTip({ delay_between_downloads_seconds: 5,
                         delay_between_downloads_jitter_seconds: 0 })
        .includes('exactly 5s'), true);
check('delay tip empty/missing config -> off',
      downloadDelayTip(null).includes('off'), true);
check('delay tip clamps base at 0',
      downloadDelayTip({ delay_between_downloads_seconds: -4 }).includes('off'),
      true);

// --- LruCache ----------------------------------------------------------------
{
  const c = new LruCache({ maxEntries: 3 });
  c.set('a', 1); c.set('b', 2); c.set('c', 3);
  check('lru keeps recent entries', c.keys(), ['a', 'b', 'c']);
  check('lru get refreshes recency', c.get('a'), 1);
  check('lru order after get', c.keys(), ['b', 'c', 'a']);
  c.set('d', 4);
  check('lru evicts least recently used', c.keys(), ['c', 'a', 'd']);
  check('lru evicted key is gone', c.peek('b'), undefined);
  check('lru size', c.size, 3);
  c.delete('a');
  check('lru delete', c.has('a'), false);
  c.set('e', 5); c.set('f', 6);
  check('lru bounded entries', c.size, 3);
  c.clear();
  check('lru clear', c.size, 0);
  const w = new LruCache({ maxEntries: 10, maxWeight: 10 });
  w.set('x', 1, 6); w.set('y', 2, 5);
  check('lru weight eviction', w.keys(), ['y']);
  w.set('z', 3, 4);
  check('lru weight keeps within cap', w.keys(), ['y', 'z']);
  w.set('big', 4, 20);
  // an individual entry heavier than the whole budget is evicted too, so the
  // cache always stays strictly within its declared memory cap
  check('lru oversized entry is evicted', w.keys(), []);
  check('lru weight resets after eviction', w.totalWeight, 0);
}
// --- cardCacheKey ------------------------------------------------------------
{
  const base = { id: 'a', title: 'T', artist: 'A', trackId: 'a', state: 'previously_seen',
    selected: false, linked: false, multi: false, queued: false, dim: false,
    artworkUrl: '/api/tracks/a/artwork?v=2', artworkRev: 0, scale: 2 };
  const k1 = cardCacheKey(base);
  check('card key deterministic', cardCacheKey({ ...base }), k1);
  check('card key changes on selection', cardCacheKey({ ...base, selected: true }) !== k1, true);
  check('card key changes on dim', cardCacheKey({ ...base, dim: true }) !== k1, true);
  check('card key changes on multi', cardCacheKey({ ...base, multi: true }) !== k1, true);
  check('card key changes on queued', cardCacheKey({ ...base, queued: true }) !== k1, true);
  check('card key changes on state', cardCacheKey({ ...base, state: 'downloaded' }) !== k1, true);
  check('card key changes on artwork revision', cardCacheKey({ ...base, artworkRev: 1 }) !== k1, true);
  check('card key changes on scale/dpr', cardCacheKey({ ...base, scale: 3 }) !== k1, true);
  check('card key changes on title', cardCacheKey({ ...base, title: 'U' }) !== k1, true);
  check('card key changes on artist', cardCacheKey({ ...base, artist: 'B' }) !== k1, true);
}
// --- createTextTruncator -----------------------------------------------------
{
  let calls = 0;
  const measure = (text) => { calls++; return text.length * 10; };
  const tr = createTextTruncator(measure);
  check('truncator short text untouched', tr.fit('abc', 'f', 100), 'abc');
  const before = calls;
  check('truncator memoizes repeated width', tr.width('abc', 'f') + tr.width('abc', 'f'), 60);
  check('truncator repeated measure adds no calls', calls, before);
  check('truncator long text ellipsis', tr.fit('abcdef', 'f', 45, '…'), 'abc…');
  const callsAfter = calls;
  check('truncator fit memoized', tr.fit('abcdef', 'f', 45, '…'), 'abc…');
  check('truncator repeated fit adds no calls', calls, callsAfter);
  check('truncator different width computes', tr.fit('abcdef', 'f', 25, '…'), 'a…');
  check('truncator ellipsis wider than max -> empty', tr.fit('abcdef', 'f', 5, '…'), '');
  check('truncator reset clears cache', (tr.clear(), tr.size()), 0);
  check('truncator null text handled', tr.fit(null, 'f', 100), '');
}
// --- rectsIntersect ----------------------------------------------------------
{
  const a = { x0: 0, y0: 0, x1: 10, y1: 10 };
  check('rect overlap', rectsIntersect(a, { x0: 5, y0: 5, x1: 15, y1: 15 }), true);
  check('rect touch counts', rectsIntersect(a, { x0: 10, y0: 10, x1: 20, y1: 20 }), true);
  check('rect disjoint', rectsIntersect(a, { x0: 11, y0: 0, x1: 20, y1: 10 }), false);
  check('rect contained', rectsIntersect(a, { x0: 2, y0: 2, x1: 3, y1: 3 }), true);
  check('rect null false', rectsIntersect(a, null), false);
}
// --- formatFileSize ----------------------------------------------------------
{
  check('size bytes', formatFileSize(0), '0 B');
  check('size small bytes', formatFileSize(999), '999 B');
  check('size kb one decimal under 10k', formatFileSize(1536), '1.5 KB');
  check('size kb rounded over 10k', formatFileSize(20480), '20 KB');
  check('size boundary 1 MiB', formatFileSize(1024 * 1024), '1.0 MB');
  check('size mb', formatFileSize(3.5 * 1024 * 1024), '3.5 MB');
  check('size invalid -> empty', formatFileSize('nope'), '');
  check('size negative -> empty', formatFileSize(-1), '');
  check('size null -> empty', formatFileSize(null), '');
}

process.exit(failed ? 1 : 0);
