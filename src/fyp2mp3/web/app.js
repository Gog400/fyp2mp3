/* fyp2mp3 — AntV G6 v5 recommendation-graph frontend.
 *
 * Layout: parent (seed) on the LEFT, recommendation branches flowing RIGHT,
 * evenly spaced (dagre `LR` rank layout, bundled inside g6.min.js).
 *
 * Canvas: left-click-drag pans the whole screen; wheel zooms; nodes are NOT
 * draggable. Hovering a node reveals a "Expand →" button on its right edge
 * (spinner while the expand request is in flight). A left click on a node
 * focuses it: the node + its linked neighbours stay bright, the incident
 * links turn blue dashed, the rest fades into the background. A second click
 * on the same node opens the track widget (art, title/artist, details +
 * actions); closing the widget keeps the focus selection. Clicking empty
 * canvas clears the selection and everything else. (The S selection tool is
 * a separate multi-select layer — see the selection section below.)
 *
 * Sessions: browser-style tabs (one graph per tab) + a stored-sessions menu.
 * Closing a tab only hides it — sessions live in SQLite; the stored-sessions
 * menu restores or permanently deletes them.
 *
 * Artwork: every image URL is served square (1:1) by the backend — embedded
 * APIC art for downloaded tracks, the download pipeline's ffmpeg square-crop
 * applied to proxied YouTube thumbnails otherwise.
 */
'use strict';

/* ------------------------------------------------------------------------ */
/* graph setup                                                               */
/* ------------------------------------------------------------------------ */
const GREY = '#3a4450';
const STATE_COLOR = {
  downloaded: '#60c42d',
  previously_seen: '#db9d0d',
  blacklisted: '#f46649',
};

const NODE_W = 200;
const NODE_H = 64;

// Cover-art avatar: a square state-colored border around the 1:1 artwork.
// Artwork is 0.6x the node height and CENTERED on the node's left edge (as the
// original layout); sized via G6's `size` attribute (width/height are ignored).
const BORDER = 2;                 // colored border width (px)
const ART_SIZE = 0.6 * NODE_H;    // 0.6x of the node height

// Avatar centre: on the node's left edge, nudged right by a quarter of the
// artwork size.
const AVATAR_CX = -NODE_W / 2 + 4 + ART_SIZE / 4;
const AVATAR_CY = 0;

// Text starts with a 14px gap from the artwork.
const TEXT_X = AVATAR_CX + ART_SIZE / 2 + 14;

// Full-detail text block: the track id row is gone, so the title and artist
// sit as a centered pair around the card's vertical middle.
const TITLE_Y = -9;
const ARTIST_Y = 9;

// Medium LOD shows only the track name, centered in the text area to the
// right of the artwork.
const MEDIUM_TITLE_X = (TEXT_X + NODE_W / 2 - 12) / 2;
const MEDIUM_TITLE_MAX_W = NODE_W / 2 - 12 - TEXT_X;

// Clamp a displayed text line: clampLine (and the other pure helpers) live in
// app.helpers.js so they can be unit-tested without a DOM/G6.

const graph = new G6.Graph({
  container: 'container',
  autoFit: 'view',
  data: { nodes: [], edges: [] },
  animation: false,

  // Zoom only: panning is implemented in app.js (see the canvas-panning block
  // near the node interaction handlers) instead of G6's built-in `drag-canvas`
  // behavior. That behavior's synthetic drag stream silently stops after an
  // edit removes a node, which used to freeze the canvas; driving the pan from
  // the reliable canvas pointer events keeps it working for every graph
  // mutation. Edges are non-interactive (pointerEvents:'none'), so a drag
  // starting on a link line still pans.
  behaviors: [
    'zoom-canvas',
  ],

  node: {
    type: 'track-node',
    style: {
      size: [NODE_W, NODE_H],   // size MUST come from graph config (v5)
      radius: 8,
    },
  },
  edge: {
    type: 'track-edge',
    style: { stroke: GREY, lineWidth: 1.5, endArrow: false,
             pointerEvents: 'none' },
  },
  layout: {
    type: 'dagre',
    rankdir: 'LR',       // parent left -> children right
    nodesep: 26,         // vertical gap between siblings (even spacing)
    ranksep: 140,        // horizontal gap between depth levels
    ranker: 'network-simplex',
  },
});

/* ------------------------------------------------------------------------ */
/* card visual state helpers (shared by key shape + baked bitmap)            */
/* ------------------------------------------------------------------------ */
function nodeLodTier(d) {
  if (d && typeof d.__lod === 'number') return d.__lod;
  return (typeof state.lodTier === 'number') ? state.lodTier : 2;
}

// Key-card paint for the non-baked tiers (0 minimal / 1 medium). Tier 2 bakes
// the same visuals into the card bitmap via computeNodeCardStyle().
function keyVisualsForData(d, tier) {
  let fill = d.__selected ? '#202932'
           : d.__multi ? '#211c2c'
           : d.__linked ? '#18242f'
           : d.__queued ? '#1c1b15' : '#1a2129';
  let stroke = d.__selected ? '#3d97ff'
             : d.__multi ? '#b06cf2'
             : d.__linked ? '#2b7ad1'
             : d.__queued ? '#6a520f'
             : d.downloaded ? '#2c5a1e' : d.blacklisted ? '#5c2a24' : '#2a323c';
  let lineWidth = d.__selected ? 2.5
                : d.__multi ? 2 : d.__linked ? 1.5 : 1;
  // Minimal LOD tier (zoomed far out): the separate badge shape is skipped,
  // so fold the registry state colour into the card itself — one shape per
  // node in total, still colour-coded.
  if (tier === 0 && !d.__selected && !d.__multi && !d.__linked
      && !d.__queued) {
    const st = d.state || 'previously_seen';
    fill = st === 'downloaded' ? '#1d3a20'
         : st === 'blacklisted' ? '#3a1e1a' : '#332c19';
    stroke = st === 'downloaded' ? '#60c42d'
           : st === 'blacklisted' ? '#f46649' : '#db9d0d';
    lineWidth = 1.2;
  }
  return { fill, stroke, lineWidth, opacity: d.__dim ? 0.48 : 1 };
}

/* ------------------------------------------------------------------------ */
/* custom node: artwork + copyable text + hover expand button                */
/* ------------------------------------------------------------------------ */
const { Rect, Image: GImage, Label: GLabel, Badge: GBadge,
        ExtensionCategory, register } = G6;

class TrackNode extends Rect {
  get data() {
    // With setData payloads the domain metadata lives under `data`
    // (G6NodeData); fall back to the datum itself for flat shapes.
    const datum = this.context.model.getNodeLikeDatum(this.id);
    return (datum && datum.data) ? datum.data : (datum || {});
  }

  getKeyStyle(attributes) {
    const d = this.data;
    const base = super.getKeyStyle(attributes);
    const tier = nodeLodTier(d);
    // The card geometry is ALWAYS the same 200x76 box: the key shape declares
    // its size explicitly so no LOD tier, label or bitmap can ever change the
    // node's height (the visible card is painted by this key shape at tiers
    // 0/1 and by the baked bitmap at tier 2 — same box either way).
    const size = { size: [NODE_W, NODE_H] };
    // At the highest-detail tier the whole static card (background, border,
    // badge, artwork, labels, status badges) is baked into ONE cached bitmap
    // child shape and blitted with a single drawImage. The key shape stays as
    // the hit-test/selection geometry only — its own paint is suppressed.
    if (tier >= 2) {
      return {
        ...base,
        ...size,
        fill: 'transparent',
        stroke: 'transparent',
        lineWidth: 0,
        opacity: 1,
        radius: 8,
        cursor: 'pointer',
      };
    }
    const key = keyVisualsForData(d, tier);
    return {
      ...base,
      ...size,
      fill: key.fill,
      lineWidth: key.lineWidth,
      stroke: key.stroke,
      opacity: key.opacity,
      radius: 8,
      cursor: 'pointer',
    };
  }

  // state-colored border: a stroked ring drawn ON TOP of the artwork, so its
  // state-colored border: a filled rounded square slightly LARGER than the
  // artwork (ART_SIZE + 2*BORDER), drawn BEHIND, so a BORDER-px colored frame
  // is visible around the artwork on all sides.
  drawBadgeShape(attributes, container) {
    const d = this.data;
    const style = {
      x: AVATAR_CX,
      y: AVATAR_CY,
      width: ART_SIZE + 2 * BORDER,
      height: ART_SIZE + 2 * BORDER,
      size: [ART_SIZE + 2 * BORDER, ART_SIZE + 2 * BORDER],
      radius: 6,
      fill: STATE_COLOR[d.state] || GREY,
      // The state-colour bulb stays readable even on a background node.
      opacity: d.__dim ? 0.58 : 1,
    };
    this.upsert('badge', Rect, style, container);
  }

  // cover art: square box, 1:1 images guaranteed by the backend (embedded APIC
  // art for downloaded tracks, square-cropped/scaled thumbnail proxy otherwise).
  drawArtworkShape(attributes, container) {
    const d = this.data;
    const style = {
      x: AVATAR_CX,
      y: AVATAR_CY,
      width: ART_SIZE,
      height: ART_SIZE,
      size: [ART_SIZE, ART_SIZE],
      radius: 5,
      fill: '#0c0f13',
      // Backend guarantees 1:1 pixels, so contained (keepAspectRatio) of a
      // square fills ART_SIZE exactly — no letterbox, correct size.
      keepAspectRatio: true,
      src: d.artworkUrl || d.thumbnail || '',
      cursor: 'pointer',
      opacity: d.__dim ? 0.28 : 1,
    };
    this.upsert('artwork', GImage, style, container);
  }

  // Medium LOD: the track name only, centered in the text area beside the
  // artwork and vertically centered on the card. Its font size is its own
  // setting (lod_medium_text_size) so it stays readable while zoomed out.
  drawMediumTitleShape(attributes, container) {
    const d = this.data;
    const size = lodMediumTextSize();
    // Truncate with the REAL rendered font (measured once per string) instead
    // of relying on word wrapping: the label stays exactly ONE line, so it can
    // never grow past the card and make the node look taller.
    const text = cardTextTruncator.fit(
      clampLine(d.title || d.label || d.trackId),
      mediumTitleFont(size), MEDIUM_TITLE_MAX_W, '…');
    const style = {
      x: MEDIUM_TITLE_X,
      y: 0,
      text,
      fontSize: size,
      fontWeight: 600,
      fill: '#e8e6e3',
      textAlign: 'center',
      textBaseline: 'middle',
      cursor: 'pointer',
      wordWrap: false,
      maxLines: 1,
      textOverflow: 'ellipsis',
      opacity: d.__dim ? 0.38 : 1,
    };
    this.upsert('title', GLabel, style, container);
  }

  drawArtistShape(attributes, container) {
    const d = this.data;
    // 1) Find the main artist FIRST (reliably, unbiased by any clamping).
    const { main, feat } = splitArtistDisplay((d.artist || '').trim());
    // 2) Clamp the WHOLE line (main + feat) to 24 symbols — " ..." lands at the
    //    real end of the line.
    const featSpace = feat ? ` ${feat}` : '';
    const clamped = clampLine(main + featSpace, 24);
    // 3) The main artist is a PREFIX of the line, so it survived intact: bold
    //    only that prefix; anything after it (the feat tail) is regular.
    const mainText = clamped.slice(0, Math.min(main.length, clamped.length));
    const featText = clamped.length > main.length ? clamped.slice(main.length) : '';
    const mainLabel = this.upsert('artist', GLabel, {
      x: TEXT_X,
      y: ARTIST_Y,
      text: mainText || ' ',
      fontSize: 11,
      fill: '#9aa4af',
      cursor: 'pointer',
      maxWidth: NODE_W - TEXT_X - 12,
      textOverflow: 'ellipsis',
      fontWeight: 700,
      opacity: d.__dim ? 0.38 : 1,
    }, container);
    if (featText) {
      let featX = TEXT_X + mainText.length * 6.5 + 2;
      try {
        const b = mainLabel && mainLabel.getGeometryBounds
          ? mainLabel.getGeometryBounds() : null;
        if (b && Array.isArray(b.max) && Array.isArray(b.min)) {
          featX = TEXT_X + (b.max[0] - b.min[0]) + 3;
        }
      } catch { /* fall back to estimate */ }
      this.upsert('artistFeat', GLabel, {
        x: featX,
        y: ARTIST_Y,
        text: featText,
        fontSize: 11,
        fill: '#9aa4af',
        cursor: 'pointer',
        maxWidth: Math.max(20, (NODE_W - TEXT_X - 12) - (featX - TEXT_X)),
        textOverflow: 'ellipsis',
        fontWeight: 400,
        opacity: d.__dim ? 0.38 : 1,
      }, container);
    }
  }

  // Multi-select checkmark pinned to the node's top-right corner. Drawn only
  // while the node is in the multi-selection set (opacity-gated so the shape
  // exists persistently but is invisible/ignored otherwise); pointerEvents is
  // off so it never intercepts canvas clicks.
  drawMultiBadgeShape(attributes, container) {
    const d = this.data;
    const style = {
      x: NODE_W / 2 - 12,
      y: -NODE_H / 2 + 10,
      text: '✓',
      fontSize: 11,
      fontWeight: 700,
      fill: '#fff',
      backgroundFill: '#b06cf2',
      backgroundRadius: 9,
      backgroundHeight: 16,
      backgroundWidth: 16,
      textAlign: 'center',
      textBaseline: 'middle',
      opacity: (d.__multi ? 1 : 0) * (d.__dim ? 0.4 : 1),
      pointerEvents: 'none',
      zIndex: 12,
    };
    this.upsert('multibadge', GBadge, style, container);
  }

  // "In download queue" amber badge pinned to the node's bottom-right corner.
  // Gated on opacity (like the check badge); pointerEvents off so it never
  // intercepts clicks. Expansion still works from the hover button regardless.
  drawQueueBadgeShape(attributes, container) {
    const d = this.data;
    const style = {
      x: NODE_W / 2 - 12,
      y: NODE_H / 2 - 10,
      text: '↻',
      fontSize: 11,
      fontWeight: 700,
      fill: '#db9d0d',
      backgroundFill: '#2f2a14',
      backgroundRadius: 9,
      backgroundHeight: 16,
      backgroundWidth: 16,
      textAlign: 'center',
      textBaseline: 'middle',
      opacity: (d.__queued ? 1 : 0) * (d.__dim ? 0.4 : 1),
      pointerEvents: 'none',
      zIndex: 12,
    };
    this.upsert('queuebadge', GBadge, style, container);
  }

  // hover-revealed expand trigger pinned to the RIGHT edge of the card.
  // The button is a child shape of the node with pointerEvents:'auto' at all
  // times, so it stays part of the node's hoverable region: while the cursor is
  // over the button the node remains hovered (built-in node hover keeps working)
  // and it vanishes when the cursor leaves both the card and the button.
  // ---------------------------------------------------------------------------
  // EXPAND BUTTON — HOW IT WORKS / WHY (read before "fixing"):
  //
  // 1) This G6 build NEVER emits the `node:click` / `canvas:click` graph events
  //    on a click — it only emits the raw `node:pointerdown` / `node:pointerup`
  //    events (and a native `click` on the shape). Originally everything (expand,
  //    copy, popup) was wired to `graph.on('node:click')`, which never fired, so
  //    every node click silently did nothing. Node-body actions therefore use
  //    `node:pointerup` (see the handler near the bottom of this file).
  //
  // 2) This button is drawn OUTSIDE the node's bounds (x = NODE_W/2 + 6), so G6
  //    won't route even `node:pointerup` to it — the hit resolves to the canvas.
  //    That is why the click is wired DIRECTLY onto the badge shape below via
  //    `badge.addEventListener('click', …)`, NOT through a graph-level handler.
  //    `badge.__fxWired` guards against re-wiring the same persistent shape.
  //
  // 3) G6 hover is bounds-based: moving the cursor from the card onto this
  //    out-of-bounds button fires `node:pointerleave`. `nodeHover` so keeps the
  //    button "active" via `state.expandFor` (so it stays reachable/clickable),
  //    and after a short grace period `scheduleExpandHide` fades it out.
  //
  // 4) `loading` is gated on `state.expanding` (cleared in expandNode's finally)
  //    because the backend graph payload carries no `expandState`, and setData
  //    merges can leave a stale 'loading' that would otherwise keep the spinner
  //    on the parent forever.
  //
  // 5) Animation: G6 in this build only repaints a shape when its NODE is
  //    re-rendered — shape.animate() and setting style.opacity directly do NOT
  //    produce a visible change. So the fade in/out is done in `fadeBtn` by
  //    writing a transient `__btnOpacity` field into the node's data and calling
  //    updateNodeData+render each animation frame. `state.expandFor` only ever
  //    holds ONE node, so a hovered button fades the previously-stuck one out and
  //    no buttons linger between nodes.
  drawExpandShape(attributes, container) {
    const d = this.data;
    // Only show the spinner while a request is genuinely in flight. The backend
    // graph payload keeps no `expandState`, but a stale one can linger through
    // setData merges — gate on the in-flight set so it always clears in finally.
    const loading = d.expandState === 'loading' && state.expanding.has(this.id);
    // Visible while an expand is in flight (spinner) or while this node's button
    // is "persisted" in state.expandFor. Hovering sets expandFor (see nodeHover),
    // so a straight hover leaves the button visible long enough to click it even
    // though G6 fires node:pointerleave when the cursor reaches the out-of-bounds
    // button. The fade in/out is driven separately through d.__btnOpacity.
    const shown = loading || state.expandFor === this.id;
    const style = {
      x: NODE_W / 2 + 6,   // just outside the card's right edge
      y: 0,
      text: loading ? '⌛ Expanding…' : 'Expand →',
      fontSize: 10,
      fontWeight: 600,
      fill: '#fff',
      backgroundFill: loading ? '#3d4c5c' : '#1783ff',
      backgroundRadius: 9,
      backgroundHeight: 20,
      backgroundWidth: loading ? 84 : 64,
      backgroundOpacity: 0.95,
      textAlign: 'center',
      textBaseline: 'middle',
      cursor: loading ? 'default' : 'pointer',
      // visible only while the node's button is shown/persisted, but ALWAYS part
      // of the node's hover hitbox (pointerEvents stays 'auto'). Opacity is
      // animated via d.__btnOpacity when a fade is running.
      opacity: ((typeof d.__btnOpacity === 'number')
        ? d.__btnOpacity : (shown ? 1 : 0)) * (d.__dim ? 0.35 : 1),
      pointerEvents: 'auto',
      zIndex: 10,
    };
    const badge = this.upsert('expandbtn', GBadge, style, container);

    // This badge is drawn OUTSIDE the node's bounds, so G6 never routes a click
    // on it to the graph-level `node:click`/`node:pointerup` handlers (the click
    // resolves to the canvas). Wire the expand action straight onto the badge's
    // own shape event instead.

    if (!badge.__fxWired) {
      badge.__fxWired = 1;
      const nodeId = this.id;
      badge.addEventListener('click', (evt) => {
        if (evt && evt.stopPropagation) evt.stopPropagation();
        if (state.expanding.has(nodeId)) return;   // already in flight → spinner
        state.expandFor = null;
        expandNode(nodeId);
      });
      // While the cursor is ON the button it must not fade out from under the
      // pointer (moving onto it fires node:pointerleave). Cancel the hide and
      // make sure the button is (still) fully visible.
      badge.addEventListener('mouseenter', () => {
        cancelExpandHide();
        revealExpandButton(nodeId);
      });
      // No mouseleave hide here: the document-level pointer tracker decides,
      // because leaving the button onto the CARD (or vice versa) must keep the
      // button visible — only leaving both hides it.
    }
  }

  render(attributes = this.parsedAttributes, container) {
    super.render(attributes, container);
    const d = this.data || {};
    const tier = nodeLodTier(d);
    if (tier >= 2) {
      // MAX DETAIL: all static card visuals (card bg/border, state badge,
      // artwork, title/artist/id labels, status badges) are baked into ONE
      // cached bitmap child shape; the key shape stays as invisible hit-test
      // geometry. Destroy any legacy vector children left from cheaper tiers.
      this.upsert('badge', Rect, false, container);
      this.upsert('artwork', GImage, false, container);
      this.upsert('title', GLabel, false, container);
      this.upsert('artist', GLabel, false, container);
      this.upsert('artistFeat', GLabel, false, container);
      this.upsert('multibadge', GBadge, false, container);
      this.upsert('queuebadge', GBadge, false, container);
      const visual = cardVisualForNode(this.id, d);
      const key = cardCacheKey(visual);
      registerCardVisual(key, visual);
      const existing = this.shapeMap.card;
      const sameSrc = existing && existing.attributes
        && existing.attributes.src === key;
      if (!sameSrc) {
        this.upsert('card', CardImageShape, {
          x: 0, y: 0, width: NODE_W, height: NODE_H, src: key,
          pointerEvents: 'none', opacity: 1, zIndex: 1,
        }, container);
      }
      // Hover/loading expand button is intentionally NOT baked: it stays a
      // separate interactive shape so hovering never invalidates card cache.
      this.drawExpandShape(attributes, container);
      return;
    }
    // Not max detail: drop the baked card shape, then build the cheap vector
    // shapes (minimal = one card shape; medium = card + badge + artwork +
    // centered track title).
    this.upsert('card', CardImageShape, false, container);
    // At the minimal tier the state colour lives in the key card itself, so no
    // separate badge shape is needed (one shape per node while zoomed out).
    if (tier >= 1) this.drawBadgeShape(attributes, container);
    else this.upsert('badge', Rect, false, container);
    if (tier >= 1) this.drawArtworkShape(attributes, container);
    else this.upsert('artwork', GImage, false, container);
    if (tier === 1) this.drawMediumTitleShape(attributes, container);
    else this.upsert('title', GLabel, false, container);
    this.upsert('artist', GLabel, false, container);
    this.upsert('artistFeat', GLabel, false, container);
    // Selection/queue badges only exist while actually flagged (saves two
    // shapes per node on large graphs; created on demand when flagged).
    if (d.__multi) this.drawMultiBadgeShape(attributes, container);
    else this.upsert('multibadge', GBadge, false, container);
    if (d.__queued) this.drawQueueBadgeShape(attributes, container);
    else this.upsert('queuebadge', GBadge, false, container);
    // Expand button: always at full detail (hover fades it), otherwise only
    // while hovered / expanding so the cheap tiers stay shape-light.
    const wantExpand = tier >= 2 || state.expandFor === this.id
      || d.expandState === 'loading'
      || typeof d.__btnOpacity === 'number';
    if (wantExpand) this.drawExpandShape(attributes, container);
    else this.upsert('expandbtn', GBadge, false, container);
  }
}

register(ExtensionCategory.NODE, 'track-node', TrackNode);


/* ------------------------------------------------------------------------ */
/* max-detail card bitmap cache / pre-scaled artwork / text measuring       */
/* ------------------------------------------------------------------------ */
// At the highest-detail LOD tier every node's static visuals (card bg/border,
// state badge, 1:1 artwork, title, artist(s), multi/queue badges)
// are baked ONCE into an offscreen canvas and blitted with a single
// drawImage() per frame. The hover/expand button stays a separate G6 shape so
// hovering never invalidates a baked card.
const CARD_FONT_TITLE = 'normal normal 600 12.5px system-ui,sans-serif';
const CARD_FONT_ARTIST_MAIN = 'normal normal 700 11px system-ui,sans-serif';
const CARD_FONT_ARTIST_FEAT = 'normal normal 400 11px system-ui,sans-serif';
const CARD_FONT_BADGE = 'normal normal 700 11px system-ui,sans-serif';
const CARD_BITMAP_PAD = 2;
const CARD_BADGE_SIZE = 16;

function createBakeCanvas(w, h) {
  const width = Math.max(1, Math.ceil(w));
  const height = Math.max(1, Math.ceil(h));
  if (typeof OffscreenCanvas !== 'undefined') {
    try { return new OffscreenCanvas(width, height); } catch { /* fallback */ }
  }
  const c = document.createElement('canvas');
  c.width = width;
  c.height = height;
  return c;
}

function cardBakeScale() {
  const dpr = Math.max(1, Number(window.devicePixelRatio) || 1);
  // ~3x logical resolution gives crisp text/artwork when blitted at typical
  // max-detail zoom (0.68–2x) without making a single card expensive; the LRU
  // weight cap keeps total memory bounded on HiDPI displays.
  return Math.min(4, Math.max(3, dpr * 2));
}

// Offscreen 2D context used for measurement; the memoized truncator ensures
// measureText only runs once per (text, font[, maxWidth]).
let cardMeasureCtx = null;
function measureCardText(text, font) {
  if (!cardMeasureCtx) {
    const c = createBakeCanvas(4, 4);
    cardMeasureCtx = c.getContext('2d');
  }
  cardMeasureCtx.font = font;
  return cardMeasureCtx.measureText(text).width;
}
const cardTextTruncator = createTextTruncator(measureCardText);

// ---- artwork pre-scale store (createImageBitmap, center-crop -> target px) --
// Each URL is center-cropped to 1:1 and resized ONCE to the exact pixel size
// the baked card needs; the baked card then draws that bitmap without any
// source-rect crop/scale in per-frame loops.
const artworkSlots = new Map();       // slotKey -> { status, rev, canvas }
const artworkSubscribers = new Map(); // slotKey -> Set(nodeId)
let artworkTick = 0;
let artworkFlushScheduled = false;
const pendingArtworkNodes = new Set();

function cropScaleArtwork(source, px) {
  const c = createBakeCanvas(px, px);
  const ctx = c.getContext('2d');
  const sw = source.width || source.naturalWidth || 0;
  const sh = source.height || source.naturalHeight || 0;
  if (!sw || !sh) return c;
  const s = Math.min(sw, sh);
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = 'high';
  ctx.drawImage(source, (sw - s) / 2, (sh - s) / 2, s, s, 0, 0, px, px);
  return c;
}

function ensureArtworkSlot(url, px) {
  if (!url) return { slotKey: '', canvas: null, rev: 0 };
  const slotKey = `${url}|${px}`;
  let slot = artworkSlots.get(slotKey);
  if (!slot) {
    slot = { status: 'loading', rev: 0, canvas: null };
    artworkSlots.set(slotKey, slot);
    startArtworkLoad(url, px, slotKey);
  } else if (artworkSlots.size > 800) {
    // bounded metadata (oldest finished slots); actual bitmap cache is LRU
    for (const [k, v] of artworkSlots) {
      if (v.status !== 'loading') artworkSlots.delete(k);
      if (artworkSlots.size <= 600) break;
    }
  }
  return slot;
}

function startArtworkLoad(url, px, slotKey) {
  const finish = (canvas, ok) => {
    const slot = artworkSlots.get(slotKey);
    if (!slot) return;
    slot.canvas = canvas || null;
    slot.status = ok ? 'ready' : 'error';
    slot.rev += 1;
    artworkReadyTick++;
    notifyArtworkSubscribers(slotKey);
    for (const id of (artworkSubscribers.get(slotKey) || [])) {
      pendingArtworkNodes.add(id);
    }
  };
  if (typeof fetch === 'function' && typeof createImageBitmap === 'function') {
    fetch(url).then((res) => {
      if (!res.ok) throw new Error(`artwork ${res.status}`);
      return res.blob();
    }).then(async (blob) => {
      // Decode off the main thread; center-crop to 1:1 and resize to the exact
      // display pixel size ONCE (createImageBitmap does the scaling off-thread
      // where supported). The baked card then just drawImage()s the result.
      const probe = await createImageBitmap(blob);
      const sw = probe.width || 0;
      const sh = probe.height || 0;
      const s = Math.max(1, Math.min(sw, sh));
      const sx = Math.max(0, Math.floor((sw - s) / 2));
      const sy = Math.max(0, Math.floor((sh - s) / 2));
      let result;
      try {
        result = await createImageBitmap(blob, sx, sy, s, s, {
          resizeWidth: px, resizeHeight: px, resizeQuality: 'high',
        });
      } catch {
        result = cropScaleArtwork(probe, px);
      }
      try { probe.close && probe.close(); } catch { /* ignore */ }
      return result;
    }).then((art) => {
      finish(art, true);
    }).catch(() => {
      // fall back to <img> decode (covers browsers without createImageBitmap)
      loadArtworkWithImg(url, px, finish);
    });
  } else {
    loadArtworkWithImg(url, px, finish);
  }
}

function loadArtworkWithImg(url, px, finish) {
  try {
    const img = new Image();
    img.decoding = 'async';
    img.onload = () => {
      try { finish(cropScaleArtwork(img, px), true); }
      catch { finish(null, false); }
    };
    img.onerror = () => finish(null, false);
    img.src = url;
  } catch { finish(null, false); }
}

let artworkReadyTick = 0;
function notifyArtworkSubscribers(slotKey) {
  // Batch all pending artwork-ready node refreshes into one graph update/draw
  // per animation frame so hundreds of image loads never redraw per image.
  if (artworkFlushScheduled) return;
  artworkFlushScheduled = true;
  const flush = () => {
    artworkFlushScheduled = false;
    const ids = pendingArtworkNodes;
    if (!ids.size) return;
    const patches = [];
    for (const id of ids) {
      if (graph.getElementData(id)) {
        patches.push({ id, data: { __artTick: artworkReadyTick } });
      }
    }
    ids.clear();
    if (patches.length) {
      try { graph.updateNodeData(patches); graph.draw(); } catch { /* ignore */ }
    }
  };
  if (typeof requestAnimationFrame === 'function') {
    requestAnimationFrame(flush);
  } else setTimeout(flush, 0);
}

function registerArtworkSubscriber(slotKey, nodeId) {
  if (!slotKey) return;
  let set = artworkSubscribers.get(slotKey);
  if (!set) { set = new Set(); artworkSubscribers.set(slotKey, set); }
  set.add(nodeId);
}

// ---- card visual descriptor + bitmap cache ---------------------------------
const cardRegistry = new Map();   // cache key -> visual descriptor
const cardBitmapCache = new LruCache({
  maxEntries: 320,
  maxWeight: 96 * 1024 * 1024,    // bytes of canvas backing stores
});

function cardVisualForNode(nodeId, d) {
  const title = d.title || d.label || d.trackId || nodeId;
  const state = d.state || 'previously_seen';
  const artworkUrl = d.artworkUrl || d.thumbnail || '';
  const scale = cardBakeScale();
  let slotKey = '';
  let artRev = 0;
  let artworkReady = false;
  if (artworkUrl) {
    const px = Math.max(8, Math.round(ART_SIZE * scale));
    slotKey = `${artworkUrl}|${px}`;
    // Do NOT start network loads here: TrackNode.render runs for every node
    // in the graph (including culled/off-screen ones). The image is requested
    // lazily in bakeCardBitmap(), which only runs for visible cards.
    const slot = artworkSlots.get(slotKey);
    artRev = slot ? slot.rev : 0;
    artworkReady = !!(slot && slot.canvas);
    registerArtworkSubscriber(slotKey, nodeId);
  }
  return {
    id: d.trackId || nodeId,
    nodeId,
    title,
    artist: d.artist || '',
    state,
    downloaded: !!d.downloaded,
    blacklisted: !!d.blacklisted,
    selected: !!d.__selected,
    linked: !!d.__linked,
    multi: !!d.__multi,
    queued: !!d.__queued,
    dim: !!d.__dim,
    artworkUrl,
    artworkSlot: slotKey,
    artworkRev: artRev,
    artworkReady,
    scale,
  };
}

function registerCardVisual(key, visual) {
  cardRegistry.set(key, visual);
  // keep registry bounded (old entries are stale state keys)
  if (cardRegistry.size > 2000) {
    let drop = cardRegistry.size - 1500;
    for (const k of cardRegistry.keys()) {
      cardRegistry.delete(k);
      if (--drop <= 0) break;
    }
  }
}

// Rounded-rect path matching G6's canvas path generator (quarter-circle arcs).
function roundedRectPath(ctx, x, y, w, h, radius) {
  const r = Math.max(0, Math.min(Number(radius) || 0, Math.abs(w) / 2, Math.abs(h) / 2));
  ctx.moveTo(x + r, y);
  ctx.lineTo(x + w - r, y);
  if (r) ctx.arc(x + w - r, y + r, r, -Math.PI / 2, 0);
  ctx.lineTo(x + w, y + h - r);
  if (r) ctx.arc(x + w - r, y + h - r, r, 0, Math.PI / 2);
  ctx.lineTo(x + r, y + h);
  if (r) ctx.arc(x + r, y + h - r, r, Math.PI / 2, Math.PI);
  ctx.lineTo(x, y + r);
  if (r) ctx.arc(x + r, y + r, r, Math.PI, Math.PI * 1.5);
  ctx.closePath();
}

function drawCardLabel(ctx, text, x, y, font, color, alpha, opts = {}) {
  if (!text) return;
  const align = opts.align || 'left';
  const maxWidth = opts.maxWidth;
  const fitted = (Number.isFinite(maxWidth) && maxWidth > 0)
    ? cardTextTruncator.fit(text, font, maxWidth, opts.ellipsis || '…')
    : text;
  ctx.save();
  ctx.globalAlpha = alpha;
  ctx.font = font;
  ctx.fillStyle = color;
  ctx.textAlign = align;
  ctx.textBaseline = 'middle';
  // G6's canvas text renderer offsets horizontal start by lineWidth/2 (0.5px).
  const dx = align === 'center' ? 0.5 : 0.5;
  ctx.fillText(fitted, x + dx, y);
  ctx.restore();
}

// Bake one max-detail card bitmap. Draws in exact node-local coordinates
// (card spans x -100..100, y -38..38) with a scale transform, so layout and
// styling mirror the G6 vector shapes exactly.
function bakeCardBitmap(key, visual) {
  const v = visual;
  const scale = v.scale || cardBakeScale();
  // keyVisualsForData expects the raw node-data flag names (__selected etc).
  const keyStyle = keyVisualsForData({
    __selected: v.selected, __linked: v.linked, __multi: v.multi,
    __queued: v.queued, __dim: v.dim,
    downloaded: v.downloaded, blacklisted: v.blacklisted, state: v.state,
  }, 2);
  const dim = v.dim;

  // text strings mirror the node's title + artist labels (no track id)
  const titleText = clampLine(v.title || v.label || v.trackId);
  const { main, feat } = splitArtistDisplay((v.artist || '').trim());
  const featSpace = feat ? ` ${feat}` : '';
  const clampedArtist = clampLine(main + featSpace, 24);
  const mainText = clampedArtist.slice(0, Math.min(main.length, clampedArtist.length));
  const featText = clampedArtist.length > main.length
    ? clampedArtist.slice(main.length) : '';
  const mainWidth = cardTextTruncator.width(mainText, CARD_FONT_ARTIST_MAIN);
  const featX = TEXT_X + mainWidth + 4;
  const titleMaxWidth = NODE_W - TEXT_X - 12;
  const artistMaxWidth = NODE_W - TEXT_X - 12;
  const featMaxWidth = Math.max(20, (NODE_W - TEXT_X - 12) - (featX - TEXT_X));
  const titleFitted = cardTextTruncator.fit(titleText, CARD_FONT_TITLE, titleMaxWidth, '…');
  const mainFitted = cardTextTruncator.fit(mainText, CARD_FONT_ARTIST_MAIN, artistMaxWidth, '…');
  const featFitted = featText
    ? cardTextTruncator.fit(featText, CARD_FONT_ARTIST_FEAT, featMaxWidth, '…')
    : '';

  // Compute bitmap bounds: full card + left badge/artwork protrusion + any
  // text overflow to the right (text is not clipped to the card by G6).
  const left = Math.min(
    -NODE_W / 2 - keyStyle.lineWidth / 2,
    AVATAR_CX - (ART_SIZE + 2 * BORDER) / 2,
  ) - CARD_BITMAP_PAD;
  const top = -NODE_H / 2 - keyStyle.lineWidth / 2 - CARD_BITMAP_PAD;
  const baseRight = NODE_W / 2 + keyStyle.lineWidth / 2 + CARD_BITMAP_PAD;
  let textRight = baseRight;
  if (titleFitted) {
    textRight = Math.max(textRight,
      TEXT_X + cardTextTruncator.width(titleFitted, CARD_FONT_TITLE) + 2);
  }
  if (mainFitted) {
    textRight = Math.max(textRight,
      TEXT_X + cardTextTruncator.width(mainFitted, CARD_FONT_ARTIST_MAIN) + 2);
  }
  if (featFitted) {
    textRight = Math.max(textRight,
      featX + cardTextTruncator.width(featFitted, CARD_FONT_ARTIST_FEAT) + 2);
  }
  const right = Math.max(baseRight, textRight + CARD_BITMAP_PAD);
  const bottom = NODE_H / 2 + keyStyle.lineWidth / 2 + CARD_BITMAP_PAD;
  const logicalW = right - left;
  const logicalH = bottom - top;

  const canvas = createBakeCanvas(logicalW * scale, logicalH * scale);
  const ctx = canvas.getContext('2d');
  ctx.setTransform(scale, 0, 0, scale, -left * scale, -top * scale);

  // 1) card background + border (opacity keyStyle.opacity when dimmed)
  ctx.save();
  ctx.globalAlpha = keyStyle.opacity;
  ctx.beginPath();
  roundedRectPath(ctx, -NODE_W / 2, -NODE_H / 2, NODE_W, NODE_H, 8);
  ctx.fillStyle = keyStyle.fill;
  ctx.fill();
  if (keyStyle.lineWidth > 0) {
    ctx.lineWidth = keyStyle.lineWidth;
    ctx.strokeStyle = keyStyle.stroke;
    ctx.stroke();
  }
  ctx.restore();

  // 2) state-colour badge behind the artwork (opacity 0.58 when dimmed)
  ctx.save();
  ctx.globalAlpha = dim ? 0.58 : 1;
  ctx.beginPath();
  roundedRectPath(ctx, AVATAR_CX - (ART_SIZE + 2 * BORDER) / 2,
    AVATAR_CY - (ART_SIZE + 2 * BORDER) / 2,
    ART_SIZE + 2 * BORDER, ART_SIZE + 2 * BORDER, 6);
  ctx.fillStyle = STATE_COLOR[v.state] || GREY;
  ctx.fill();
  ctx.restore();

  // 3) 1:1 artwork with rounded clip (fill + image share opacity 0.28 dimmed)
  const artAlpha = dim ? 0.28 : 1;
  const artX = AVATAR_CX - ART_SIZE / 2;
  const artY = AVATAR_CY - ART_SIZE / 2;
  let artCanvas = null;
  if (v.artworkUrl) {
    // Lazy: kick off the (pre-cropped/pre-scaled) artwork load only when this
    // card is actually baked for a visible node.
    const px = Math.max(8, Math.round(ART_SIZE * scale));
    const slot = ensureArtworkSlot(v.artworkUrl, px);
    artCanvas = slot && slot.canvas ? slot.canvas : null;
  }
  ctx.save();
  ctx.globalAlpha = artAlpha;
  ctx.beginPath();
  roundedRectPath(ctx, artX, artY, ART_SIZE, ART_SIZE, 5);
  ctx.fillStyle = '#0c0f13';
  ctx.fill();
  ctx.clip();
  if (artCanvas) {
    ctx.drawImage(artCanvas, artX, artY, ART_SIZE, ART_SIZE);
  }
  ctx.restore();

  // 4) text labels (opacity 0.38 when dimmed)
  const textAlpha = dim ? 0.38 : 1;
  drawCardLabel(ctx, titleFitted, TEXT_X, TITLE_Y,
    CARD_FONT_TITLE, '#e8e6e3', textAlpha, { maxWidth: titleMaxWidth });
  drawCardLabel(ctx, mainFitted, TEXT_X, ARTIST_Y,
    CARD_FONT_ARTIST_MAIN, '#9aa4af', textAlpha, { maxWidth: artistMaxWidth });
  if (featFitted) {
    drawCardLabel(ctx, featFitted, featX, ARTIST_Y,
      CARD_FONT_ARTIST_FEAT, '#9aa4af', textAlpha, { maxWidth: featMaxWidth });
  }

  // 5) status badges (multi-select check / in-queue amber)
  const drawBadge = (cx, cy, bg, fg, glyph, alpha) => {
    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.beginPath();
    roundedRectPath(ctx, cx - CARD_BADGE_SIZE / 2, cy - CARD_BADGE_SIZE / 2,
      CARD_BADGE_SIZE, CARD_BADGE_SIZE, 9);
    ctx.fillStyle = bg;
    ctx.fill();
    ctx.font = CARD_FONT_BADGE;
    ctx.fillStyle = fg;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(glyph, cx + 0.5, cy);
    ctx.restore();
  };
  if (v.multi) {
    drawBadge(NODE_W / 2 - 12, -NODE_H / 2 + 10,
      '#b06cf2', '#fff', '✓', dim ? 0.4 : 1);
  }
  if (v.queued) {
    drawBadge(NODE_W / 2 - 12, NODE_H / 2 - 10,
      '#2f2a14', '#db9d0d', '↻', dim ? 0.4 : 1);
  }

  return { canvas, left, top, width: logicalW, height: logicalH };
}

function resolveCardBitmap(key) {
  if (!key) return null;
  let desc = cardBitmapCache.get(key);
  if (desc) return desc;
  const visual = cardRegistry.get(key);
  if (!visual) return null;
  try {
    desc = bakeCardBitmap(key, visual);
  } catch {
    desc = null;
  }
  if (!desc) return null;
  const weight = Math.max(1, (desc.canvas.width || 1) * (desc.canvas.height || 1) * 4);
  cardBitmapCache.set(key, desc, weight);
  return desc;
}

// Custom low-level G6 shape: draws the baked max-detail card bitmap in one
// drawImage() call. Subclasses G6's image display object so it participates in
// the normal scene graph; nodeName is unique so it gets our style renderer.
const CardLowLevelShape = G6.getExtension('shape', 'image');
class CardImageShape extends CardLowLevelShape {
  constructor(config) {
    super({ ...config, type: 'card-image' });
  }
}

function drawCardShape(ctx, object) {
  const key = (object.attributes && object.attributes.src)
    || (object.parsedStyle && object.parsedStyle.src);
  const desc = resolveCardBitmap(key);
  if (!desc) return;
  ctx.drawImage(desc.canvas, desc.left, desc.top, desc.width, desc.height);
}
const cardStyleRenderer = {
  applyStyleToContext(ctx) {
    // Baked bitmaps already contain their exact opacity; make sure no alpha
    // leaks in from a previous shape in the optimized renderer path.
    ctx.globalAlpha = 1;
  },
  render(ctx, parsedStyle, object) { drawCardShape(ctx, object); },
  drawToContext(ctx, object) { drawCardShape(ctx, object); },
};

function installCardShapeRenderer() {
  try {
    const canvas = graph.getCanvas && graph.getCanvas();
    if (!canvas || !canvas.getLayers) return;
    const layers = canvas.getLayers();
    for (const name of Object.keys(layers)) {
      const layer = layers[name];
      const lc = layer && layer.context;
      if (!lc) continue;
      if (lc.styleRendererFactory) {
        lc.styleRendererFactory['card-image'] = cardStyleRenderer;
      }
      for (const plugin of (lc.renderingPlugins || [])) {
        const pc = plugin && plugin.context;
        if (pc && pc.styleRendererFactory) {
          pc.styleRendererFactory['card-image'] = cardStyleRenderer;
        }
      }
    }
  } catch { /* optional fast path */ }
}

// ---- viewport frustum culling ----------------------------------------------
// Large max-detail graphs: off-screen nodes/edges are hidden (style.visibility)
// so G6 skips them entirely. A generous screen-space margin means nodes enter
// the culling window (and get their card bitmap baked) before they are
// actually visible — no pop-in. Cheap on small graphs (disabled).
const CULL_MIN_NODES = 80;
const CULL_MARGIN_PX = 220;
const cullNodeVisible = new Map();
const cullEdgeVisible = new Map();
let cullScheduled = false;
let cullingReady = false;
// Incremental LOD switch job (declared here because the culling pass below
// consults it; driven by applyLodTier() further down).
let lodJobToken = 0;
let lodJob = null;         // { token, tier, chunk, queue: [nodeId] }

function viewportWorldRect() {
  try {
    const [w, h] = graph.getSize();
    const a = graph.getCanvasByViewport([0, 0]);
    const b = graph.getCanvasByViewport([w, h]);
    return {
      x0: Math.min(a[0], b[0]), y0: Math.min(a[1], b[1]),
      x1: Math.max(a[0], b[0]), y1: Math.max(a[1], b[1]),
    };
  } catch {
    return { x0: 0, y0: 0, x1: 0, y1: 0 };
  }
}

function applyViewportCulling(/* force */) {
  let nodes, edges, zoomNow;
  try {
    const data = graph.getData();
    nodes = data.nodes || [];
    edges = data.edges || [];
    zoomNow = Number(graph.getZoom());
  } catch { return; }
  if (!nodes.length) {
    cullNodeVisible.clear(); cullEdgeVisible.clear(); cullingReady = false;
    return;
  }
  if (state.nodeCount < CULL_MIN_NODES) {
    if (cullingReady) {
      // restore everything once when a graph shrinks/falls under threshold
      const np = [], ep = [];
      for (const [id, vis] of cullNodeVisible) {
        if (!vis) {
          const st = { ...((graph.getElementData(id) || {}).style || {}),
            visibility: 'visible' };
          np.push({ id, style: st });
        }
      }
      for (const [id, vis] of cullEdgeVisible) {
        if (!vis) {
          const st = { ...((graph.getElementData(id) || {}).style || {}),
            visibility: 'visible' };
          ep.push({ id, style: st });
        }
      }
      cullNodeVisible.clear(); cullEdgeVisible.clear(); cullingReady = false;
      if (np.length) graph.updateNodeData(np);
      if (ep.length) graph.updateEdgeData(ep);
      if (np.length || ep.length) graph.draw();
    }
    return;
  }
  const zoom = Math.max(0.001, Number(zoomNow) || 1);
  const margin = CULL_MARGIN_PX / zoom;
  const vr = viewportWorldRect();
  const view = {
    x0: vr.x0 - margin, y0: vr.y0 - margin,
    x1: vr.x1 + margin, y1: vr.y1 + margin,
  };
  // Node world bounds include the card plus protruding artwork badge / expand
  // button margin; edges use endpoint AABB (cubic-horizontal control points
  // keep the curve within the endpoint bounds plus a small vertical margin).
  const nodeHalfW = NODE_W / 2 + 14;
  const nodeHalfH = NODE_H / 2 + 8;
  const nodePatches = [];
  const nodeVis = new Map();
  for (const n of nodes) {
    const pos = graph.getElementPosition(n.id);
    if (!pos) continue;
    const rect = {
      x0: pos[0] - nodeHalfW, x1: pos[0] + nodeHalfW,
      y0: pos[1] - nodeHalfH, y1: pos[1] + nodeHalfH,
    };
    const vis = rectsIntersect(rect, view);
    nodeVis.set(n.id, vis);
    const datum = graph.getElementData(n.id) || {};
    const curStyle = datum.style || {};
    const curVis = curStyle.visibility || 'visible';
    const wantVis = vis ? 'visible' : 'hidden';
    const patch = {};
    let need = false;
    if (curVis !== wantVis) {
      patch.style = { ...curStyle, visibility: wantVis };
      need = true;
    }
    // Keep the detail tier in step with the camera: a node that just scrolled
    // in missed the incremental LOD sweep, and once that sweep is finished any
    // visible node still carrying an older tier is caught up here.
    if (vis && typeof state.lodTier === 'number'
        && Number((datum.data || {}).__lod) !== state.lodTier
        && (curVis !== 'visible' || !lodJob)) {
      patch.data = { __lod: state.lodTier };
      need = true;
    }
    if (need) {
      const p = { id: n.id };
      if (patch.style) p.style = patch.style;
      if (patch.data) p.data = patch.data;
      nodePatches.push(p);
    }
  }
  const edgePatches = [];
  const edgeVis = new Map();
  for (const e of edges) {
    const s = graph.getElementPosition(e.source);
    const t = graph.getElementPosition(e.target);
    if (!s || !t) continue;
    const rect = {
      x0: Math.min(s[0], t[0]) - 6, x1: Math.max(s[0], t[0]) + 6,
      y0: Math.min(s[1], t[1]) - 56, y1: Math.max(s[1], t[1]) + 56,
    };
    const vis = rectsIntersect(rect, view);
    edgeVis.set(e.id, vis);
    const curStyle = (graph.getElementData(e.id) || {}).style || {};
    const curVis = curStyle.visibility || 'visible';
    const want = vis ? 'visible' : 'hidden';
    if (curVis !== want) {
      edgePatches.push({ id: e.id,
        style: { ...curStyle, visibility: want } });
    }
  }
  // commit maps (after building patches)
  for (const [id, v] of nodeVis) cullNodeVisible.set(id, v);
  for (const [id, v] of edgeVis) cullEdgeVisible.set(id, v);
  cullingReady = true;
  try {
    if (nodePatches.length) graph.updateNodeData(nodePatches);
    if (edgePatches.length) graph.updateEdgeData(edgePatches);
    if (nodePatches.length || edgePatches.length) graph.draw();
  } catch { /* never let culling break interaction */ }
}

function scheduleViewportCulling() {
  if (cullScheduled) return;
  cullScheduled = true;
  const run = () => {
    cullScheduled = false;
    applyViewportCulling();
  };
  if (typeof requestAnimationFrame === 'function') requestAnimationFrame(run);
  else setTimeout(run, 0);
}

function resetCullingForNewGraph() {
  cullNodeVisible.clear();
  cullEdgeVisible.clear();
  cullingReady = false;
  cullScheduled = false;
  cardRegistry.clear();
  artworkSubscribers.clear();
  pendingArtworkNodes.clear();
}

/* ------------------------------------------------------------------------ */
/* rendering performance: G6 renderer optimization + zoom level-of-detail   */
/* ------------------------------------------------------------------------ */
function enableRendererOptimizations() {
  try {
    const canvas = graph.getCanvas && graph.getCanvas();
    if (!canvas || !canvas.getLayers) return;
    const layers = canvas.getLayers();
    for (const name of Object.keys(layers)) {
      const renderer = canvas.getRenderer(name);
      const cfg = renderer && renderer.getConfig && renderer.getConfig();
      if (cfg) cfg.enableRenderingOptimization = true;
    }
  } catch { /* optional perf flag — never break rendering */ }
}

function currentLodThresholds() {
  const cur = settingsData && settingsData.current;
  if (!cur) return undefined;
  return {
    full: cur.lod_full_detail_zoom,
    medium: cur.lod_medium_detail_zoom,
  };
}

// Font size of the centered track name on the medium-detail card (px).
const LOD_MEDIUM_TEXT_DEFAULT = 16;
function lodMediumTextSize() {
  const v = settingsData && settingsData.current
    ? settingsData.current.lod_medium_text_size : null;
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? n : LOD_MEDIUM_TEXT_DEFAULT;
}

// Canvas font string matching the medium-detail label (600 weight).
function mediumTitleFont(size) {
  return `normal normal 600 ${size || LOD_MEDIUM_TEXT_DEFAULT}px `
    + 'system-ui,sans-serif';
}

function currentLodTier() {
  let zoom = 1;
  try { zoom = graph.getZoom(); } catch { zoom = 1; }
  return lodTierForZoom(zoom, currentLodThresholds());
}

// Re-render every node at the current zoom even when the tier itself did not
// change (e.g. the medium text size was edited in Settings).
function reapplyLodTier() {
  state.lodTier = null;
  refreshLodTier();
}

/* ------------------------------------------------------------------------ */
/* LOD switching: incremental + viewport-first                               */
/* ------------------------------------------------------------------------ */
// Switching EVERY node to the new tier in one go means baking hundreds of card
// bitmaps inside a single frame — the spike felt when zooming IN past a tier
// threshold (zoom-out rebuilds cheap shapes and is fast). The switch is
// therefore spread over a few animation frames and limited to the nodes that
// are actually on screen (nearest the viewport centre first). Off-screen nodes
// keep their cheaper tier and are switched the moment the culling pass shows
// them, so nothing is ever rendered at the wrong detail.
function cancelLodJob() {
  lodJob = null;
  lodJobToken++;
}

// On-screen node ids, nearest-to-centre first.
function lodVisibleQueue() {
  const out = [];
  let nodes;
  try {
    nodes = graph.getData().nodes || [];
    const vr = viewportWorldRect();
    const cx = (vr.x0 + vr.x1) / 2, cy = (vr.y0 + vr.y1) / 2;
    const margin = 40;
    for (const n of nodes) {
      const pos = graph.getElementPosition(n.id);
      if (!pos) continue;
      const inView = pos[0] + NODE_W / 2 >= vr.x0 - margin
        && pos[0] - NODE_W / 2 <= vr.x1 + margin
        && pos[1] + NODE_H / 2 >= vr.y0 - margin
        && pos[1] - NODE_H / 2 <= vr.y1 + margin;
      if (!inView) continue;
      out.push({ id: n.id, d: Math.abs(pos[0] - cx) + Math.abs(pos[1] - cy) });
    }
  } catch { return []; }
  out.sort((a, b) => a.d - b.d);
  return out.map((x) => x.id);
}

function applyLodTier(tier) {
  const ids = lodVisibleQueue();
  const token = ++lodJobToken;
  // ~6 frames worst case: enough to spread the bitmap bakes, short enough that
  // the user sees the whole screen switch almost immediately.
  const chunk = Math.max(24, Math.ceil(ids.length / 6));
  lodJob = { token, tier, chunk, queue: ids };
  const step = () => {
    if (!lodJob || lodJob.token !== token) return;
    const batch = lodJob.queue.splice(0, lodJob.chunk);
    if (batch.length) {
      try {
        graph.updateNodeData(
          batch.map((id) => ({ id, data: { __lod: tier } })));
        graph.draw();
      } catch { /* never let an LOD switch break interaction */ }
    }
    if (lodJob && lodJob.token === token) {
      if (lodJob.queue.length) {
        if (typeof requestAnimationFrame === 'function') {
          requestAnimationFrame(step);
        } else setTimeout(step, 0);
      } else {
        lodJob = null;
      }
    }
  };
  if (typeof requestAnimationFrame === 'function') requestAnimationFrame(step);
  else step();
}

// Update node __lod flags when the zoom crosses a tier threshold. Cheap no-op
// while the tier is unchanged (called on every pan/zoom transform — only the
// first crossing starts a switch job).
function refreshLodTier() {
  const tier = currentLodTier();
  if (tier === state.lodTier) return;
  let nodes;
  try { nodes = graph.getData().nodes || []; } catch { return; }
  if (!nodes.length) { state.lodTier = tier; cancelLodJob(); return; }
  state.lodTier = tier;
  applyLodTier(tier);
}

let panningTimer = 0;
function markPanningActive() {
  try { document.body.classList.add('is-panning'); } catch { /* ignore */ }
  if (panningTimer) clearTimeout(panningTimer);
  panningTimer = setTimeout(() => {
    panningTimer = 0;
    try { document.body.classList.remove('is-panning'); } catch { /* ignore */ }
  }, 160);
}

graph.on('afterrender', () => {
  enableRendererOptimizations();
  installCardShapeRenderer();
  refreshLodTier();
  scheduleViewportCulling();
});
graph.on('aftertransform', () => {
  // Before a LOD tier switch triggers node updates/draw (which would render
  // every node at the new detail), refresh visibility for the current camera
  // so off-screen nodes stay hidden and never bake/fetch cards.
  if (currentLodTier() !== state.lodTier) applyViewportCulling(false);
  refreshLodTier();
  scheduleViewportCulling();
  markPanningActive();
});

/* ------------------------------------------------------------------------ */
/* custom edge: blue dashed focus links, everything else fades back          */
/* ------------------------------------------------------------------------ */
class TrackEdge extends G6.CubicHorizontal {
  getKeyStyle(attributes) {
    const base = super.getKeyStyle(attributes);
    const d = this.edgeDatum();
    // Links are visual only: pointerEvents:'none' keeps them out of hit
    // testing so clicking a link line does nothing and a drag starting on it
    // reaches the canvas (pans the view). Re-asserted on every branch because
    // focus/dim repaints rebuild the key style.
    const inert = { pointerEvents: 'none' };
    if (d.__focus) {
      return {
        ...base,
        ...inert,
        stroke: '#3d97ff',
        lineWidth: 2.5,
        lineDash: [7, 5],
        opacity: 1,
      };
    }
    if (d.__dim) {
      return {
        ...base,
        ...inert,
        stroke: GREY,
        lineWidth: 1.5,
        lineDash: [],
        opacity: 0.16,
      };
    }
    return {
      ...base,
      ...inert,
      stroke: GREY,
      lineWidth: 1.5,
      lineDash: [],
      opacity: 1,
    };
  }

  edgeDatum() {
    try {
      const datum = this.context.model.getEdgeDatum(this.id);
      return (datum && datum.data) || {};
    } catch { return {}; }
  }
}

register(ExtensionCategory.EDGE, 'track-edge', TrackEdge);

/* ------------------------------------------------------------------------ */
/* app state                                                                 */
/* ------------------------------------------------------------------------ */
const state = {
  tabs: [],          // open session names, left -> right
  current: null,     // active session name (must be in tabs)
  expanding: new Set(),   // track ids with an expand request in flight
  expandingAll: false,    // true while a bulk "expand all selected" is running
  hovered: null,     // currently hovered node id
  expandFor: null,   // node id whose expand button is currently shown (persists
                     // briefly after the cursor leaves, so you can still reach it)
  expandHideTimer: null,  // timeout that fades the persisted expand button out
  sessions: [],      // last-known session rows (for the store menu)
  selected: null,    // node id whose track widget is open (accent highlight)
  popupData: null,   // track data currently shown in the widget
  // Current zoom level-of-detail tier (0 minimal, 1 medium, 2 full); drives
  // TrackNode.render so huge graphs stay smooth when zoomed out.
  lodTier: 2,
  nodeCount: 0,      // last loaded graph size (drives large-graph shortcuts)
  // Multi-select mode (the S hotkey). Completely SEPARATE from `selected` —
  // it is a Set of track ids with its own __multi visual (check badge +
  // violet border), so it can never be confused with the widget accent.
  selectionMode: false,
  multiSelected: new Set(),
  // Track ids currently present in the download queue (ANY status) — such
  // tracks are locked out of the selection tool (non-selectable / re-queueable)
  // and get an amber "in queue" visual on their node.
  queueIds: new Set(),
  queueFlagged: new Set(),
  // Right-side download-queue panel (collapsed header + expandable body).
  queue: {
    expanded: false,      // accordion open?
    filter: 'all',        // all | completed | queued | failed
    timer: null,          // pending setTimeout id for the next poll
    lastStatus: null,     // last /api/downloads/queue payload
    lastCompleted: null,  // track_id of the most recently completed download
    lastDestination: '',  // chosen download folder ('' -> downloads wait)
  },
};

let settingsData = null;        // GET /api/settings payload (LOD thresholds)

const LS_KEY = 'fyp2mp3.tabs.v1';

function saveTabs() {
  try {
    localStorage.setItem(LS_KEY, JSON.stringify(
      { tabs: state.tabs, current: state.current }));
  } catch { /* private mode etc. — non-fatal */ }
}

function loadSavedTabs() {
  try {
    const raw = JSON.parse(localStorage.getItem(LS_KEY) || 'null');
    if (raw && Array.isArray(raw.tabs)) return raw;
  } catch { /* corrupt storage — ignore */ }
  return null;
}

/* ------------------------------------------------------------------------ */
/* helpers                                                                   */
/* ------------------------------------------------------------------------ */
const $status = document.getElementById('status');
const $stats = document.getElementById('stats');
const $toast = document.getElementById('toast');
const $loading = document.getElementById('loading');
const $loadingMsg = document.getElementById('loading-msg');

let toastTimer = null;
function showToast(html) {
  $toast.innerHTML = html;
  $toast.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $toast.classList.remove('show'), 1500);
}

function setStatus(text) {
  $status.textContent = text;
}

function showLoading(msg) {
  $loadingMsg.textContent = msg || 'loading…';
  $loading.classList.add('show');
}

function hideLoading() {
  $loading.classList.remove('show');
}

async function fetchJSON(url, options) {
  const res = await fetch(url, options);
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).error || detail; } catch { /* noop */ }
    throw new Error(`${res.status}: ${detail}`);
  }
  return res.json();
}

/* Scheduler-aware request budget. Interactive YouTube actions (node Expand,
 * paste-URL lookup, direct downloads) may now WAIT in the backend's priority
 * queue while an active track download finishes (non-preemptive gate) before
 * executing. A plain fetch has no timeout, but a stuck request must never
 * hang a spinner forever; the budget comfortably covers waiting out one
 * full track download (media fetch + pacing, typically far under 90s). */
const SCHEDULER_WAIT_BUDGET_MS = 120000;   // >= one active track download

/* AbortSignal.timeout is available in all modern browsers; a manual
 * AbortController fallback keeps older ones working (no timeout, no crash). */
function timeoutSignal(ms) {
  if (typeof AbortSignal !== 'undefined' && AbortSignal.timeout) {
    return AbortSignal.timeout(ms);
  }
  return undefined;
}

/* fetchJSON with the scheduler wait budget: for interactive YouTube calls.
 * A 503 ("scheduler busy" — the wait budget on the SERVER elapsed) surfaces
 * as a clear error instead of an opaque failure. */
async function fetchJSONWithBudget(url, options = {}) {
  return fetchJSON(url, { ...options,
                          signal: timeoutSignal(SCHEDULER_WAIT_BUDGET_MS) });
}

/* POST a JSON body and parse the JSON reply (the one wrapper every mutating
 * call uses, so the header boilerplate lives in exactly one place). */
function postJSON(url, body) {
  return fetchJSON(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

/* POST with the scheduler wait budget (interactive YouTube actions). */
function postJSONWithBudget(url, body) {
  return fetchJSONWithBudget(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

/* clipboard with fallback (http origins lack the async clipboard API) */
async function copyText(text, label) {
  let ok = false;
  try {
    await navigator.clipboard.writeText(text);
    ok = true;
  } catch {
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.cssText = 'position:fixed;opacity:0;left:-999px';
      document.body.appendChild(ta);
      ta.select();
      ok = document.execCommand('copy');
      ta.remove();
    } catch { ok = false; }
  }
  // confirmation is the bottom toast only
  showToast(ok
    ? `copied <b>${escapeHtml(label || text)}</b>`
    : `copy failed: <b>${escapeHtml(text)}</b>`);
  return ok;
}

/* escapeHtml comes from app.helpers.js */

/* Read a node's current data, merge `patch` into it, and redraw — the one
 * helper for every "stamp a transient flag/state onto a node" action (G6 only
 * repaints a shape when its node re-renders, so every mutation funnels through
 * updateNodeData + draw). Returns the merged data, or null when the node is
 * not in the current graph. */
function updateNodeData(nodeId, patch) {
  let datum;
  try { datum = graph.getElementData(nodeId); } catch { return null; }
  if (!datum || !datum.data) return null;
  graph.updateNodeData([{ id: nodeId, data: { ...datum.data, ...patch } }]);
  graph.draw();
  return { ...datum.data, ...patch };
}

/* getElementData that never throws. G6 raises "Unknown element type of id"
 * for an id that is no longer on the graph, which happens whenever a stale id
 * survives in a selection/queue set across a node discard. Returns null. */
function nodeDatum(id) {
  try { return graph.getElementData(id); } catch { return null; }
}

/* ------------------------------------------------------------------------ */
/* graph loading / rendering                                                 */
/* ------------------------------------------------------------------------ */
/* ------------------------------------------------------------------------ */
/* artist recovery: ask the backend to fill in missing artists, then patch    */
/* the nodes as the (gated, background) metadata pulls land                   */
/* ------------------------------------------------------------------------ */
// Many recommendation pulls only carry a title. The backend recovers the artist
// from the video's own metadata (music credits, description, official-artist
// channel); the frontend only has to ask for the nodes it shows and poll the
// read-only map. Every server-side lookup is paced by the request-delay gate.
const ARTIST_POLL_MS = [2000, 6000, 15000, 30000, 60000];
let artistSyncSeq = 0;
let artistSyncReported = 0;      // seq that already toasted (one per round)

function currentMissingArtistIds(limit = 300) {
  const out = [];
  let nodes;
  try { nodes = graph.getData().nodes || []; } catch { return out; }
  for (const n of nodes) {
    const d = (n && n.data) || {};
    if (String(d.artist || '').trim()) continue;
    const id = String(d.trackId || n.id || '');
    if (id) out.push(id);
    if (out.length >= limit) break;
  }
  return out;
}

function scheduleArtistSync() {
  const missing = currentMissingArtistIds();
  const seq = ++artistSyncSeq;         // invalidates any previous round
  if (!missing.length) return;
  // Bounded, fire-and-forget: the backend answers immediately and does the
  // paced lookups in the background.
  postJSON('/api/tracks/artists/enrich',
           { ids: missing.slice(0, 60), limit: 8 }).catch(() => {});
  for (const ms of ARTIST_POLL_MS) {
    setTimeout(() => { if (seq === artistSyncSeq) pollArtistUpdates(seq); }, ms);
  }
}

async function pollArtistUpdates(seq) {
  const missing = currentMissingArtistIds();
  if (!missing.length) return;
  let res;
  try {
    res = await fetchJSON('/api/tracks/artists?ids='
      + encodeURIComponent(missing.slice(0, 200).join(',')));
  } catch { return; }
  if (seq !== artistSyncSeq) return;    // another graph took over
  const artists = (res && res.artists) || {};
  const patches = [];
  for (const [id, artist] of Object.entries(artists)) {
    if (!artist) continue;
    let datum = null;
    try { datum = graph.getElementData(id); } catch { datum = null; }
    if (!datum || !datum.data || String(datum.data.artist || '').trim()) continue;
    patches.push({ id, data: { artist } });
  }
  if (!patches.length) return;
  try {
    graph.updateNodeData(patches);       // merges `artist` only
    graph.draw();
  } catch { /* keep interactivity */ }
  // Keep the open track widget in sync with the recovered name.
  const openId = state.popupData && state.popupData.trackId;
  const hit = patches.find((p) => p.id === openId);
  if (hit && state.popupData) {
    state.popupData.artist = hit.data.artist;
    refreshWidget(state.popupData);
  }
  if (artistSyncReported !== seq) {
    artistSyncReported = seq;            // one toast per sync round
    showToast(`recovered artist name${patches.length === 1 ? '' : 's'} for `
      + `<b>${patches.length}</b> track${patches.length === 1 ? '' : 's'}`);
  }
}

function applyGraphData(data, { fit = true } = {}) {
  // Seed the LOD tier BEFORE rendering: a large graph will be auto-fit to a
  // tiny zoom, so start nodes at the minimal tier and avoid creating (and then
  // destroying) thousands of label/image shapes on the first render. When the
  // camera is preserved (fit=false, e.g. expand), keep the tier for that zoom.
  const initialNodeCount = (data.nodes || []).length;
  state.nodeCount = initialNodeCount;
  state.lodTier = fit
    ? (initialNodeCount > 80 ? 0 : 2)
    : currentLodTier();
  resetCullingForNewGraph();
  if (!fit && initialNodeCount >= CULL_MIN_NODES) {
    // Camera-preserving large re-render (e.g. expand at max-detail zoom):
    // hide everything for the very first draw so off-screen nodes don't bake
    // full card bitmaps before the culling pass reveals only visible ones.
    for (const n of (data.nodes || [])) {
      n.style = { ...(n.style || {}), visibility: 'hidden' };
    }
    for (const e of (data.edges || [])) {
      e.style = { ...(e.style || {}), visibility: 'hidden' };
    }
  }
  graph.setData(data);
  if (fit) {
    graph.render();                    // layout + autoFit
  } else {
    // Run the full dagre layout (so new nodes get proper spacing) but keep the
    // camera exactly where it was — `render()` re-runs autoFit and can also
    // shift the viewport during the async layout, so capture the camera first
    // and restore it once the render has finished.
    const zoom = graph.getZoom();
    const center = graph.getViewportCenter();
    graph.once('afterrender', () => {
      // Restore the exact previous camera. G6's absolute translate is a
      // vector relative to the current zoom (see animateCameraTo):
      // canvasCentre - translate/zoom = world centre.
      const [cx, cy] = graph.getCanvasCenter();
      const translate = [(cx - center[0]) * zoom, (cy - center[1]) * zoom];
      const vp = graph.context && graph.context.viewport;
      if (vp && typeof vp.transform === 'function') {
        vp.transform({ mode: 'absolute', translate, scale: zoom });
      } else {
        graph.translateTo(translate);
        graph.zoomTo(zoom);
      }
      graph.draw();
    });
    graph.setOptions({ autoFit: false });
    graph.render();
    graph.setOptions({ autoFit: true });
  }
  const n = (data.nodes || []).length;
  const e = (data.edges || []).length;
  const reg = data.stats && data.stats.registry ? data.stats.registry : {};
  $stats.textContent =
    `${n} nodes · ${e} edges · ` +
    `${reg.downloaded || 0}↓ ${reg.previously_seen || 0}… ${reg.blacklisted || 0}⊘`;
  applyMultiSelectionFlags();   // re-stamp __multi badges (setData cleared them)
  applyQueueFlags();            // re-stamp __queued ("in queue") badges
  applyFocusVisuals();          // re-stamp focus selection / links / dimming
  // The setup overlay is anchored on any empty session (new tabs, fresh
  // launches, or right after Clear All App Data); hide it once nodes exist.
  updateSetupOverlay((data.nodes || []).length === 0);
  // Recommendations often arrive without an artist; let the backend recover
  // them (bounded + gated) and pick the names up as they land.
  scheduleArtistSync();
  return data;
}

// Every load owns a sequence number: a newer switch invalidates the older
// request, so a slow session can never overwrite (or prematurely un-veil) the
// session the user is actually looking at.
let graphLoadSeq = 0;

// Blank the canvas (and the culling/LOD bookkeeping) so a *session switch*
// never keeps showing the previous session's graph while the next one loads.
// The canvas-anchored setup card belongs to the OLD (empty) session too, so it
// is closed here and re-decided by applyGraphData once the new payload lands.
function blankGraphCanvas() {
  cancelLodJob();
  resetCullingForNewGraph();
  closeSetupOverlay();
  try {
    graph.setData({ nodes: [], edges: [] });
    graph.render();
  } catch { /* keep going — the loader is still the honest feedback */ }
  $stats.textContent = '';
}

/* The loading veil may only drop once the graph canvas has finished mounting
 * and rendering. G6 dispatches `afterrender` from inside graph.render() (after
 * the layout + draw pass), so registering this listener BEFORE applyGraphData
 * is exact: a light tab resolves in the same frame (no artificial delay) while
 * a heavy one keeps the spinner until its canvas is actually up. The timer is
 * a safety net for a missed event only — it never paces a normal load. */
const RENDER_WAIT_FALLBACK_MS = 8000;
function nextRenderDone() {
  return new Promise((resolve) => {
    let settled = false;
    const finish = () => { if (settled) return; settled = true; resolve(); };
    try {
      graph.once('afterrender', finish);
    } catch { finish(); return; }
    setTimeout(finish, RENDER_WAIT_FALLBACK_MS);
  });
}

async function loadGraph(session, { switching = false } = {}) {
  // Switching/reloading a session starts from a clean focus selection (the
  // old node ids belong to the previous graph; G6 setData would wipe their
  // flags anyway).
  const seq = ++graphLoadSeq;
  state.selected = null;
  hidePopup();
  if (!session) {
    blankGraphCanvas();
    setStatus('no open tabs — use + to open a session');
    hideLoading();
    return null;
  }
  if (switching) {
    // A tab hide/switch is instant on the tab bar; the canvas itself goes
    // blank behind the loading veil so the user never stares at a session that
    // is no longer open (the veil names the session being loaded).
    blankGraphCanvas();
  }
  showLoading(`loading “${session}”…`);
  try {
    const url = `/api/graph/g6?session=${encodeURIComponent(session)}`;
    const data = await fetchJSON(url);
    if (seq !== graphLoadSeq) return null;    // superseded by a newer load
    // Arm the render-finished listener BEFORE handing the payload to G6.
    const rendered = nextRenderDone();
    applyGraphData(data);
    setStatus((data.nodes || []).length
      ? '' : 'empty workspace — hover a node to expand, or seed via CLI');
    await rendered;                          // veil stays until the canvas is up
    return data;
  } catch (err) {
    if (seq === graphLoadSeq) setStatus(`load failed: ${err.message}`);
    return null;
  } finally {
    // Only the newest load owns the veil: an older request finishing late must
    // not uncover the session that is still loading.
    if (seq === graphLoadSeq) hideLoading();
  }
}

async function loadSessions() {
  const data = await fetchJSON('/api/graph/sessions');
  state.sessions = data.sessions || [];
  return state.sessions;
}

/* keep the CLI-side "active session" pointer in sync with the visible tab */
async function syncBackendActive(name) {
  try {
    await fetchJSON(`/api/graph/sessions/${encodeURIComponent(name)}/use`,
                    { method: 'POST' });
  } catch { /* cosmetic only */ }
}

/* ------------------------------------------------------------------------ */
/* tab bar                                                                   */
/* ------------------------------------------------------------------------ */
const $tabs = document.getElementById('tabs');

function renderTabs() {
  $tabs.innerHTML = '';
  for (const name of state.tabs) {
    const tab = document.createElement('div');
    tab.className = 'tab' + (name === state.current ? ' active' : '');
    tab.title = state.tabs.length > 1
      ? `${name} — click to switch, double-click to rename, 👁 hides it`
      : `${name} — click to switch, double-click to rename (your only tab — `
        + 'it cannot be hidden)';

    const title = document.createElement('span');
    title.className = 'title';
    title.textContent = name;

    tab.addEventListener('click', () => switchTab(name));
    title.addEventListener('dblclick', (e) => {
      e.stopPropagation();
      startRename(title, name);
    });

    // Title first, × on the RIGHT side of the tab.
    tab.appendChild(title);

    // The very last open tab cannot be hidden (and a session can't be deleted
    // while it is the only one) — no × button, so there is nothing to click.
    if (state.tabs.length > 1) {
      const close = document.createElement('button');
      close.className = 'close';
      close.textContent = '👁';
      close.title = 'Hide this tab (the session stays stored)';
      close.addEventListener('click', (e) => {
        e.stopPropagation();
        closeTab(name);
      });
      tab.appendChild(close);
    }

    $tabs.appendChild(tab);
  }
}

function startRename(titleSpan, oldName) {
  const input = document.createElement('input');
  input.value = oldName;
  input.maxLength = 80;
  titleSpan.replaceChildren(input);
  input.focus();
  input.select();

  let done = false;
  const commit = async () => {
    if (done) return;
    done = true;
    const newName = input.value.trim();
    renderTabs();                       // restore label immediately
    if (!newName || newName === oldName) return;
    try {
      await postJSON(
        `/api/graph/sessions/${encodeURIComponent(oldName)}/rename`,
        { name: newName });
      state.tabs = state.tabs.map((t) => (t === oldName ? newName : t));
      if (state.current === oldName) state.current = newName;
      saveTabs();
      renderTabs();
      renderSessionsMenu();
      showToast(`renamed to <b>${escapeHtml(newName)}</b>`);
    } catch (err) {
      showToast(`rename failed: ${escapeHtml(err.message)}`);
    }
  };
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') commit();
    if (e.key === 'Escape') { done = true; renderTabs(); }
    e.stopPropagation();
  });
  input.addEventListener('blur', commit);
  input.addEventListener('click', (e) => e.stopPropagation());
}

async function switchTab(name) {
  if (name === state.current) return;
  state.current = name;
  saveTabs();
  renderTabs();
  // switching=true: blank the old canvas immediately and load behind the veil,
  // so the click feels instant even when the next session is heavy.
  await loadGraph(name, { switching: true });
  syncBackendActive(name);
}

// Pick the tab to activate after `name` disappears (hidden × or deleted):
// the remaining tab at the same index (nearest on the RIGHT), else the one to
// its left, else the first — never leave no active tab while tabs remain.
function nearestRemainingTab(tabs, removedIndex) {
  if (!tabs || !tabs.length) return null;
  if (removedIndex < 0) return tabs[0];
  return tabs[Math.min(removedIndex, tabs.length - 1)] || tabs[0];
}

function closeTab(name) {
  // The one and only open tab cannot be hidden — that would leave the user
  // with no session surface at all. (The × button isn't rendered for it
  // either; this is the backstop for any other closeTab caller.)
  if (state.tabs.length === 1) return;
  const idx = state.tabs.indexOf(name);
  if (idx === -1) return;
  state.tabs.splice(idx, 1);
  saveTabs();
  if (state.current === name) {
    // Always swap to the nearest remaining tab (and tell the backend so the
    // next CLI/API action doesn't point at a hidden session).
    state.current = nearestRemainingTab(state.tabs, idx);
    saveTabs();
    renderTabs();
    if (state.current) {
      loadGraph(state.current, { switching: true });
      syncBackendActive(state.current);
    } else {
      loadGraph(null);
    }
  } else {
    renderTabs();
  }
  renderSessionsMenu();
}

/* ------------------------------------------------------------------------ */
/* session export (shareable, versioned JSON)                                */
/* ------------------------------------------------------------------------ */
// The heavy lifting lives in the backend (`session_io` + services.graphs):
// this popup only picks the options, asks for the payload and hands it to the
// browser as a downloaded .json file. The same document is what
// "Import a fyp2mp3 session JSON" (setup overlay) and the CLI read.
const $exportModal = document.getElementById('export-modal');
const $exportBackdrop = document.getElementById('export-backdrop');
const $xmSession = document.getElementById('xm-session');
const $xmSummary = document.getElementById('xm-summary');
// Last folder a session JSON was exported into (the save picker's start dir).
let exportDir = '';

function exportOptions() {
  return {
    downloaded_only: document.getElementById('xm-downloaded').checked,
    exclude_blacklisted: document.getElementById('xm-exclude-blacklisted').checked,
  };
}

function exportModalOpen() {
  return $exportModal.classList.contains('show');
}

function closeExportModal() {
  $exportModal.classList.remove('show');
  $exportBackdrop.classList.remove('show');
}

/* Ask the backend for the export document with the current options (cheap:
   one local DB read) and show what would be shared. */
let exportPreviewSeq = 0;
async function refreshExportPreview() {
  const seq = ++exportPreviewSeq;
  const opts = exportOptions();
  $xmSummary.className = 'xm-summary';
  $xmSummary.textContent = 'counting…';
  try {
    const payload = await postJSON('/api/graph/export', {
      session: state.current, ...opts,
    });
    if (seq !== exportPreviewSeq) return null;
    const st = payload.stats || {};
    $xmSummary.textContent =
      `${st.tracks || 0} track(s) · ${st.edges || 0} link(s)` +
      (st.filtered_out ? ` · ${st.filtered_out} filtered out` : '') +
      ` · format v${payload.format_version}`;
    document.getElementById('xm-download').disabled = !(st.tracks > 0);
    return payload;
  } catch (err) {
    if (seq !== exportPreviewSeq) return null;
    $xmSummary.className = 'xm-summary error';
    $xmSummary.textContent = `could not build the export: ${err.message}`;
    document.getElementById('xm-download').disabled = true;
    return null;
  }
}

function openExportModal() {
  closeAllPopovers();
  hidePopup();
  if (!state.current) {
    showToast('no session open to export');
    return;
  }
  $xmSession.innerHTML = `session <b>${escapeHtml(state.current)}</b>`;
  $exportModal.classList.add('show');
  $exportBackdrop.classList.add('show');
  refreshExportPreview();
}

function exportFilename(payload) {
  const name = (payload.session || state.current || 'session')
    .replace(/[^\w.-]+/g, '_').slice(0, 60) || 'session';
  const stamp = new Date().toISOString().slice(0, 10);
  return `fyp2mp3-${name}-${stamp}.json`;
}

document.getElementById('btn-export').addEventListener('click', (e) => {
  e.stopPropagation();
  openExportModal();
});
document.getElementById('xm-close').addEventListener('click', closeExportModal);
document.getElementById('xm-cancel').addEventListener('click', closeExportModal);
$exportBackdrop.addEventListener('mousedown', closeExportModal);
for (const id of ['xm-downloaded', 'xm-exclude-blacklisted']) {
  document.getElementById(id).addEventListener('change', refreshExportPreview);
}
document.getElementById('xm-download').addEventListener('click', async () => {
  const btn = document.getElementById('xm-download');
  btn.disabled = true;
  const payload = await refreshExportPreview();
  btn.disabled = !(payload && payload.stats && payload.stats.tracks > 0);
  if (!payload) return;
  const opts = exportOptions();
  // No browser-native download dialog: pick the destination folder in the
  // project's own in-app browser, then write the shareable document there
  // server-side (POST /api/graph/export with `path`, the CLI parity flow).
  closeExportModal();
  openFolderBrowser({
    initial: exportDir || state.queue.lastDestination || '',
    title: '💾 Save session JSON',
    confirmLabel: 'Save here',
    onSelect: async (dir) => {
      const target = `${dir.replace(/\/+$/, '')}/${exportFilename(payload)}`;
      try {
        await postJSON('/api/graph/export', {
          session: state.current, path: target, ...opts,
        });
        exportDir = dir;
        showToast(`exported <b>${escapeHtml(payload.session)}</b> · `
          + `${payload.stats.tracks} track(s) → `
          + `<b>${escapeHtml(target.split('/').pop())}</b>`);
      } catch (err) {
        showToast(`export failed: ${escapeHtml(err.message)}`);
      }
    },
  });
});

/* ------------------------------------------------------------------------ */
/* empty-session setup overlay (mixed sources: links + library + folders)    */
/* ------------------------------------------------------------------------ */
const $setup = document.getElementById('setup-overlay');
const $soCreate = document.getElementById('so-create');

const setupState = {
  links: [''],     // YouTube URL / video id rows (last row is the active one)
  library: [],     // picked {id, title, artist}
  folders: [''],   // folder path rows
};
// The picked shareable-session document (4th panel): `data` is the parsed JSON
// used for the info preview and the import request, `filename` the chosen
// file's basename (`''` -> the row shows its "No file chosen" placeholder).
const setupImport = { data: null, filename: '', path: '', dir: '' };
let libPickerOpen = false;

function setupHasSources() {
  return !!setupImport.data
    || setupState.links.some((s) => (s || '').trim())
    || setupState.library.length > 0
    || setupState.folders.some((s) => (s || '').trim());
}

function updateSetupButton() {
  const has = setupHasSources();
  $soCreate.disabled = !has;
  $soCreate.textContent = has ? 'Create' : 'Pick a source';
}

function openSetupOverlay() {
  renderLinkRows();
  renderFolderRows();
  renderLibraryPanel();
  renderImportRow();
  $setup.classList.add('show');
}

function closeSetupOverlay() {
  $setup.classList.remove('show');
}

// The overlay is anchored on the canvas for every empty session: show it when
// the current session has 0 nodes, hide it once the user populates the graph.
function updateSetupOverlay(empty) {
  if (empty && state.current) openSetupOverlay();
  else closeSetupOverlay();
}

function resetSetupState() {
  setupState.links = [''];
  setupState.library = [];
  setupState.folders = [''];
  libPickerOpen = false;
  renderLinkRows();
  renderFolderRows();
  renderLibraryPanel();
  resetImportRow();
  updateSetupButton();
}

function focusLastInput(hostId) {
  const inputs = document.querySelectorAll(`#${hostId} input`);
  const last = inputs[inputs.length - 1];
  if (last) { last.focus(); const t = last.value.length; last.setSelectionRange(t, t); }
}

/* Shared expandable text-row pattern (links + folders): an active input row, a
   shadowed/muted ghost "+" row underneath when it has a value, and an × on
   every populated/extra row to remove it (clearing back to a single empty row
   when it was the last one). Rows with a browse action (folders) put the browse
   button LAST so it is the row's right-most control, flush against the input's
   right edge. */
function textRowEl(host, list, i, val, placeholder, rerender, onBrowse) {
  const row = document.createElement('div');
  row.className = 'so-row';
  const input = document.createElement('input');
  input.type = 'text';
  input.placeholder = placeholder;
  input.value = val;
  input.addEventListener('input', () => {
    list[i] = input.value;
    refreshTextExtras(host, list);
  });
  row.appendChild(input);
  const rm = document.createElement('button');
  rm.className = 'so-rm';
  rm.textContent = '×';
  rm.title = 'Remove this row';
  rm.style.visibility = 'hidden';
  rm.addEventListener('click', () => {
    list.splice(i, 1);
    if (!list.length) list.push('');
    rerender();
    focusLastInput(host.id);
  });
  row.appendChild(rm);
  row.__rm = rm;
  if (onBrowse) {
    const browse = document.createElement('button');
    browse.className = 'so-browse';
    browse.textContent = '📁';
    browse.title = 'Browse for a folder';
    browse.addEventListener('click', (e) => { e.stopPropagation(); onBrowse(i); });
    row.appendChild(browse);
  }
  return row;
}

function ghostEl(list, rerender, text, host) {
  const g = document.createElement('div');
  g.className = 'so-ghost';
  g.innerHTML = `<span class="plus">＋</span><span>${text}</span>`;
  g.style.display = 'none';
  g.addEventListener('click', () => { list.push(''); rerender(); focusLastInput(host.id); });
  return g;
}

function refreshTextExtras(host, list) {
  const rows = Array.from(host.querySelectorAll('.so-row'));
  const ghost = host.querySelector('.so-ghost');
  rows.forEach((row, i) => {
    const val = list[i] || '';
    const isLast = i === rows.length - 1;
    row.__rm.style.visibility =
      ((val.trim() && isLast) || !isLast) ? 'visible' : 'hidden';
  });
  const lastVal = (list[list.length - 1] || '').trim();
  if (ghost) ghost.style.display = lastVal ? '' : 'none';
  updateSetupButton();   // a single typed value must enable "Create" immediately
}

/* --- panel 1: paste YouTube link(s) -------------------------------------- */
function renderLinkRows() {
  const host = document.getElementById('so-links');
  host.innerHTML = '';
  const list = setupState.links;
  list.forEach((val, i) => host.appendChild(
    textRowEl(host, list, i, val,
              'https://youtube.com/watch?v=…  or  video id', renderLinkRows)));
  host.appendChild(ghostEl(list, renderLinkRows, 'add another link', host));
  refreshTextExtras(host, list);
  updateSetupButton();
}

/* --- panel 3: add local folder path(s) ----------------------------------- */
function renderFolderRows() {
  const host = document.getElementById('so-folders');
  host.innerHTML = '';
  const list = setupState.folders;
  list.forEach((val, i) => host.appendChild(
    textRowEl(host, list, i, val, '/path/to/music/folder', renderFolderRows,
              (idx) => openFolderBrowser({
                initial: list[idx] || '',
                onSelect: (p) => { list[idx] = p; renderFolderRows(); focusLastInput(host.id); },
              }))));
  host.appendChild(ghostEl(list, renderFolderRows, 'add another folder', host));
  refreshTextExtras(host, list);
  updateSetupButton();
}

/* --- panel 2: pick local library track(s) --------------------------------- */
function renderLibraryPanel() {
  const host = document.getElementById('so-library');
  host.innerHTML = '';
  setupState.library.forEach((t, i) => {
    const row = document.createElement('div');
    row.className = 'so-lib';
    const name = document.createElement('span');
    name.className = 'name';
    name.textContent = t.title || t.id;
    name.title = t.artist ? `${t.artist} - ${t.title || t.id}` : (t.title || t.id);
    row.appendChild(name);
    const meta = document.createElement('span');
    meta.className = 'meta';
    // Preview-only clamp: 3x the old limit (24) so the artist is readable in the
    // picker. This does NOT touch the graph node's artist clamping.
    meta.textContent = (t.artist || '').slice(0, 72);
    row.appendChild(meta);
    const rm = document.createElement('button');
    rm.className = 'so-rm';
    rm.textContent = '×';
    rm.title = 'Remove this track';
    rm.addEventListener('click', () => {
      setupState.library.splice(i, 1);
      renderLibraryPanel();
      updateSetupButton();
    });
    row.appendChild(rm);
    host.appendChild(row);
  });
  const ghost = document.createElement('div');
  ghost.className = 'so-ghost';
  ghost.innerHTML = '<span class="plus">＋</span><span>pick a track</span>';
  ghost.addEventListener('click', openLibPicker);
  host.appendChild(ghost);
  updateSetupButton();
}

/* Inline library search picker inside panel 2 (same /api/library/tracks feed
   the old new-tab picker used). Opens as just the search line — no empty box
   beneath — and grows the results list only once something is typed. Clicking
   anywhere OUTSIDE the search line drops the untouched picker. */
function openLibPicker() {
  if (libPickerOpen) return;
  libPickerOpen = true;
  const host = document.getElementById('so-library');
  const picker = document.createElement('div');
  picker.className = 'so-picker';
  picker.innerHTML =
    `<input class="sp-search" type="text" placeholder="Type to search title / artist…">`;
  host.appendChild(picker);
  const search = picker.querySelector('.sp-search');
  let list = null;              // results list — created once a query exists
  let timer = null;

  const dropPicker = () => {
    document.removeEventListener('mousedown', dropOnOutside);
    libPickerOpen = false;
    picker.remove();
  };

  // Clicking anywhere other than the search line drops the empty picker: an
  // untouched "+" line must not survive a click elsewhere.
  const dropOnOutside = (e) => {
    if (search.contains(e.target)) return;   // keep typing
    if (list && list.contains(e.target)) return;  // result rows select below
    dropPicker();
  };
  document.addEventListener('mousedown', dropOnOutside);

  search.addEventListener('input', () => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const q = search.value.trim();
      if (!q) {                             // query cleared -> back to bare line
        if (list) { list.innerHTML = ''; list = null; }
        return;
      }
      if (!list) {
        list = document.createElement('div');
        list.className = 'sp-list';
        picker.appendChild(list);
      }
      try {
        const data = await fetchJSON(
          `/api/library/tracks?limit=30&q=${encodeURIComponent(q)}`);
        list.innerHTML = '';
        if (!data.tracks.length) {
          list.innerHTML = '<div class="sp-empty">no matches</div>';
          return;
        }
        for (const t of data.tracks) {
          const item = document.createElement('div');
          item.className = 'sp-item';
          item.textContent = t.title || t.id;
          const small = document.createElement('small');
          small.textContent = (t.artist || '').slice(0, 30);
          item.appendChild(small);
          item.addEventListener('click', () => {
            if (!setupState.library.some((x) => x.id === t.id)) {
              setupState.library.push(
                { id: t.id, title: t.title, artist: t.artist });
            }
            dropPicker();
            renderLibraryPanel();
          });
          list.appendChild(item);
        }
      } catch (err2) {
        list.innerHTML = `<div class="sp-empty">${escapeHtml(err2.message)}</div>`;
      }
    }, 250);
  });
  search.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') dropPicker();
  });
  search.focus();
}

/* --- import a shared session JSON ---------------------------------------- */
// The counterpart of the Export popup: pick a `fyp2mp3.session` document (or a
// legacy snapshot / flat list — the backend understands both), create a NEW
// session from it and open it. Tracks the local library already has keep their
// own state, so a shared session shows correct downloaded/blacklisted badges.
//
// The picker is the project's own in-app browser (#folder-browser, the same
// modal the folder panels use) in file mode — never the OS file dialog. It
// returns an absolute path, so the preview text comes back through
// GET /api/fs/read; the import itself is the main bottom Create pill.
const IMPORT_FILE_EXTS = 'json';

function importSummaryText(parsed) {
  const st = parsed && parsed.stats ? parsed.stats : {};
  const version = parsed && parsed.format_version
    ? `format v${parsed.format_version}` : 'legacy snapshot';
  const name = parsed && parsed.session ? `“${parsed.session}” · ` : '';
  return `${name}${st.tracks || 0} track(s), ${st.edges || 0} link(s) · ${version}`;
}

function resetImportRow() {
  setupImport.data = null;
  setupImport.filename = '';
  setupImport.path = '';
  renderImportRow();
}

/* Accept an already-read session document (drag & drop, or the picker's file
 * text): sniff it for instant feedback and stamp the row's preview. */
function acceptImportText(text, filename, path) {
  try {
    const parsed = JSON.parse(text);
    // Sniff client-side for instant feedback; the backend validates for real.
    const ok = parsed && (Array.isArray(parsed) ? parsed.length
      : Array.isArray(parsed.tracks));
    if (!ok) {
      setupImport.data = null;
      setupImport.filename = '';
      setupImport.path = '';
      renderImportRow();
      updateSetupButton();
      showToast('that file does not look like a fyp2mp3 session JSON');
      return false;
    }
    setupImport.data = parsed;
    setupImport.filename = filename || '';
    setupImport.path = path || '';
  } catch (err) {
    setupImport.data = null;
    setupImport.filename = '';
    setupImport.path = '';
    renderImportRow();
    updateSetupButton();
    showToast(`could not read the file: ${escapeHtml(err.message)}`);
    return false;
  }
  renderImportRow();
  updateSetupButton();
  return true;
}

/* The whole import row (its read-only field included) opens the in-app picker
 * modal in JSON-file mode. */
function openImportPicker() {
  openFolderBrowser({
    initial: setupImport.dir || '',
    files: IMPORT_FILE_EXTS,
    onSelect: (path) => readImportPath(path),
  });
}

/* The picker / the path field returns a path (the browser never sees the
 * bytes): read the text back from the local server, then preview + arm the
 * Create pill. A failed read disarms any previously parsed document but keeps
 * the typed path in the field so it can be corrected. */
async function readImportPath(path) {
  try {
    const res = await fetchJSON(
      `/api/fs/read?path=${encodeURIComponent(path)}`);
    setupImport.dir = path.replace(/\/[^/]*$/, '') || setupImport.dir;
    acceptImportText(res.text, res.name || path.split('/').pop(), res.path || path);
  } catch (err) {
    if (setupImport.data) {
      setupImport.data = null;
      setupImport.filename = '';
      setupImport.path = '';
      const host = document.getElementById('so-import');
      if (host) renderImportNote(host);
      updateSetupButton();
    }
    showToast(`could not read the file: ${escapeHtml(err.message)}`);
  }
}

/* Drag & drop a .json straight onto the row (browser-side read). */
async function readImportFile(f) {
  try {
    acceptImportText(await f.text(), f.name);
  } catch (err) {
    showToast(`could not read the file: ${escapeHtml(err.message)}`);
  }
}

function renderImportRow() {
  const host = document.getElementById('so-import');
  if (!host) return;
  host.innerHTML = '';
  const row = document.createElement('div');
  row.className = 'so-row import-row';

  // Exactly the folder-row shape: an ENTERABLE path field with a dimmed
  // placeholder plus the 📁 browse button pinned to the right. Type/paste a
  // path and press Enter (or leave the field), or use the button for the
  // in-app picker.
  const input = document.createElement('input');
  input.type = 'text';
  input.placeholder = '/path/to/session/file';
  input.value = setupImport.path || setupImport.filename || '';
  input.title = 'Path to a fyp2mp3 session JSON file';
  input.spellcheck = false;
  input.addEventListener('input', () => {
    // Editing the path invalidates whatever document was parsed before, so a
    // half-typed path can never leave a stale preview armed on the Create pill.
    const typed = input.value.trim();
    if (!setupImport.data) return;
    if (typed === (setupImport.path || setupImport.filename)) return;
    setupImport.data = null;
    setupImport.filename = '';
    setupImport.path = '';
    renderImportNote(host);
    updateSetupButton();
  });
  input.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    const typed = input.value.trim();
    if (typed) readImportPath(typed);
  });
  // `change` fires on blur when the value was edited (Enter already handled it).
  input.addEventListener('change', () => {
    const typed = input.value.trim();
    if (typed && typed !== setupImport.path) readImportPath(typed);
  });
  row.appendChild(input);

  const browse = document.createElement('button');
  browse.className = 'so-browse';
  browse.textContent = '📁';
  browse.title = 'Browse for a fyp2mp3 session JSON file';
  browse.addEventListener('click', (e) => { e.stopPropagation(); openImportPicker(); });
  row.appendChild(browse);
  host.appendChild(row);

  renderImportNote(host);

  // Drag & drop a .json straight onto the row.
  host.ondragover = (e) => { e.preventDefault(); };
  host.ondrop = (e) => {
    e.preventDefault();
    const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
    if (f) readImportFile(f);
  };
}

/* The panel's info preview line (the picked document's summary, else the
 * explanation of what a session JSON carries). Re-rendered on its own so the
 * path field keeps focus/caret while the user is typing. */
function renderImportNote(host) {
  let note = host.querySelector('.so-note');
  if (!note) {
    note = document.createElement('div');
    note.className = 'so-note';
    note.style.cssText = 'color:var(--faint); font-size:11px; margin-top:6px;';
    host.appendChild(note);
  }
  note.textContent = setupImport.data
    ? importSummaryText(setupImport.data)
    : 'Exported with the Export button. Only static track/graph data travels — '
      + 'no audio files, no artwork.';
}

/* Create a new session from the picked shareable document and open it. Runs
 * from the main Create pill (there is no separate Import button any more). */
async function importPickedSession() {
  if (!setupImport.data) return;
  const parsed = setupImport.data;
  const name = (parsed && !Array.isArray(parsed) && parsed.session)
    || (setupImport.filename || '').replace(/\.json$/i, '') || 'imported session';
  try {
    const res = await postJSON('/api/graph/import', {
      snapshot: parsed,
      name,
    });
    const stats = res.stats || {};
    if (res.renamed) {
      showToast(`a session named <b>${escapeHtml(name)}</b> already exists — `
        + `imported as <b>${escapeHtml(res.session)}</b>`);
    }
    // The empty placeholder session this overlay belongs to has done its job.
    const placeholder = state.current;
    state.tabs = state.tabs.filter((t) => t !== placeholder);
    if (!state.tabs.includes(res.session)) state.tabs.push(res.session);
    saveTabs();
    await loadSessions();
    renderSessionsMenu();
    resetImportRow();
    // openTabFor switches the viewport immediately (blank canvas + the shared
    // loading veil) and only resolves once the imported graph has rendered.
    await openTabFor(res.session);
    showToast(`imported <b>${escapeHtml(res.session)}</b> · `
      + `${stats.tracks || 0} track(s), ${stats.edges || 0} link(s)`);
  } catch (err) {
    showToast(`import failed: ${escapeHtml(err.message)}`);
    updateSetupOverlay(true);   // keep the setup card up so nothing is lost
  }
}

/* --- dynamic action button ----------------------------------------------- */
/* The one bottom pill both workflows go through: a picked session JSON imports
 * a new session, everything else seeds/creates the mixed session. The viewport
 * is switched to the target session up front (blank canvas + shared loading
 * veil) so a heavy session never freezes the previous tab on screen. */
async function createMixedSession() {
  const links = setupState.links.map((s) => (s || '').trim()).filter(Boolean);
  const library = setupState.library.map((t) => t.id);
  const folders = setupState.folders.map((s) => (s || '').trim()).filter(Boolean);
  if (!setupImport.data && !links.length && !library.length && !folders.length) {
    return;
  }
  $soCreate.disabled = true;
  closeSetupOverlay();
  blankGraphCanvas();
  showLoading(setupImport.data ? 'importing session…' : 'creating session…');
  try {
    if (setupImport.data) {
      await importPickedSession();
      return;
    }
    const res = await postJSONWithBudget('/api/graph/mixed', {
      links, library_ids: library, folders,
      session: state.current, force: true,
    });
    // Surface skipped sources (invalid folders/links, empty folders).
    const sk = res.skipped || {};
    if (sk.missing_folders && sk.missing_folders.length) {
      showToast(`skipped missing folder(s): <b>` +
        `${escapeHtml(sk.missing_folders.map((f) => f.split('/').pop() || f).join(', '))}</b>`);
    } else if (sk.invalid_links && sk.invalid_links.length) {
      showToast(`skipped invalid link(s): <b>${escapeHtml(sk.invalid_links.join(', '))}</b>`);
    } else if (sk.empty_folders && sk.empty_folders.length) {
      showToast('skipped folder(s) with no supported audio files');
    }
    const name = (res.session && res.session.name) ? res.session.name
      : (res.session || state.current);
    // loadGraph keeps the veil up until the freshly seeded graph has rendered.
    await loadGraph(name, { switching: true });
  } catch (err) {
    // e.g. "nothing could be imported — …" -> keep the setup overlay open
    showToast(escapeHtml(err.message));
    updateSetupOverlay(true);
  } finally {
    $soCreate.disabled = !setupHasSources();
    hideLoading();
  }
}
$soCreate.addEventListener('click', createMixedSession);

/* ------------------------------------------------------------------------ */
/* in-app folder browser (OS-style directory picker)                        */
/* The server runs on the same machine and lists real subdirectories, so a   */
/* navigate-and-pick modal returns genuine absolute paths. Reused by the     */
/* setup folder panel, the Settings library scan paths, and the download     */
/* destination picker.                                                       */
/* ------------------------------------------------------------------------ */
const $fb = document.getElementById('folder-browser');
const $fbBackdrop = document.getElementById('fb-backdrop');
const fbState = { path: '', parent: null, subdirs: [], files: [], onSelect: null,
                  fileExt: '', selectedFile: '' };

/* `files` switches the browser into file-picking mode (comma-separated
 * extensions, e.g. "json"): matching files are listed alongside the
 * subdirectories and clicking one selects it instead of navigating. The same
 * modal serves the folder panels, the Settings scan paths, the queue
 * destination picker and the session-JSON save picker — mode is decided by the
 * caller, not by a second dialog. `title`/`confirmLabel` only reword the
 * folder mode (e.g. "Save session JSON" / "Save here"). */
function openFolderBrowser({ initial = '', onSelect, files = '',
                             title, confirmLabel }) {
  fbState.onSelect = onSelect || null;
  fbState.fileExt = files || '';
  fbState.selectedFile = '';
  document.getElementById('fb-title').textContent = title
    || (fbState.fileExt ? '⇩ Choose a file' : '📁 Choose a folder');
  document.getElementById('fb-select').textContent = confirmLabel
    || (fbState.fileExt ? 'Use this file' : 'Use this folder');
  $fb.classList.add('show');
  $fbBackdrop.classList.add('show');
  document.getElementById('fb-input').value = initial;
  fbLoad(initial || undefined);
}

function closeFolderBrowser() {
  $fb.classList.remove('show');
  $fbBackdrop.classList.remove('show');
  fbState.onSelect = null;
  fbState.fileExt = '';
  fbState.selectedFile = '';
}

function fbOpen() {
  return $fb.classList.contains('show');
}

async function fbLoad(path) {
  const list = document.getElementById('fb-list');
  const err = document.getElementById('fb-err');
  err.textContent = '';
  fbState.selectedFile = '';
  list.innerHTML = '<div class="fb-empty">loading…</div>';
  document.getElementById('fb-input').value = path || '';
  try {
    const q = new URLSearchParams();
    if (path) q.set('path', path);
    if (fbState.fileExt) q.set('files', fbState.fileExt);
    const data = await fetchJSON(`/api/fs/list?${q.toString()}`);
    fbState.path = data.path;
    fbState.parent = data.parent;
    const up = document.getElementById('fb-up');
    up.disabled = !data.parent || data.parent === data.path;
    list.innerHTML = '';
    const subdirs = data.subdirs || [];
    const files = data.files || [];
    if (!subdirs.length && !files.length) {
      list.innerHTML = fbState.fileExt
        ? '<div class="fb-empty">no matching files here</div>'
        : '<div class="fb-empty">no subfolders here</div>';
      return;
    }
    for (const name of subdirs) {
      const item = document.createElement('div');
      item.className = 'fb-item';
      item.innerHTML = `<span class="ic">📁</span><span class="nm">${escapeHtml(name)}</span>`;
      item.title = `${fbState.path}/${name}`;
      item.addEventListener('click', () => fbLoad(`${fbState.path}/${name}`));
      list.appendChild(item);
    }
    for (const f of files) {
      const item = document.createElement('div');
      item.className = 'fb-item file';
      item.innerHTML = `<span class="ic">📄</span>`
        + `<span class="nm">${escapeHtml(f.name)}</span>`
        + `<span class="sz">${formatFileSize(f.size)}</span>`;
      item.title = f.path;
      item.addEventListener('click', () => {
        fbState.selectedFile = f.path;
        for (const el of list.querySelectorAll('.fb-item.selected')) {
          el.classList.remove('selected');
        }
        item.classList.add('selected');
      });
      // A double-click picks the file straight away (one fewer step).
      item.addEventListener('dblclick', () => {
        fbState.selectedFile = f.path;
        fbConfirmSelection();
      });
      list.appendChild(item);
    }
  } catch (err2) {
    list.innerHTML = '';
    err.textContent = err2.message;
  }
}

/* Confirm the modal's current choice: the selected file in file mode, else the
 * browsed directory (the original folder-picker behaviour). */
function fbConfirmSelection() {
  const cb = fbState.onSelect;
  if (fbState.fileExt && !fbState.selectedFile) {
    document.getElementById('fb-err').textContent = 'pick a file first';
    return;
  }
  const picked = fbState.fileExt ? fbState.selectedFile : fbState.path;
  if (!cb || !picked) return;
  closeFolderBrowser();
  cb(picked);
}

document.getElementById('fb-up').addEventListener('click', () => {
  if (fbState.parent && fbState.parent !== fbState.path) fbLoad(fbState.parent);
});
document.getElementById('fb-go').addEventListener('click', () => {
  fbLoad(document.getElementById('fb-input').value.trim());
});
document.getElementById('fb-input').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') fbLoad(e.target.value.trim());
});
document.getElementById('fb-select').addEventListener('click', fbConfirmSelection);
document.getElementById('fb-cancel').addEventListener('click', closeFolderBrowser);
document.getElementById('fb-close').addEventListener('click', closeFolderBrowser);
$fbBackdrop.addEventListener('mousedown', closeFolderBrowser);

function positionPop(pop, anchor) {
  const r = anchor.getBoundingClientRect();
  pop.style.top = `${r.bottom + 6}px`;
  pop.style.left = `${Math.min(r.left, window.innerWidth - 340)}px`;
}

// Clicking + immediately creates and switches to a fresh empty session tab
// (existing auto-naming logic) — no pop-up modal. The canvas-integrated setup
// overlay then appears (applyGraphData shows it for a 0-node session).
document.getElementById('btn-new-tab').addEventListener('click', async (e) => {
  e.stopPropagation();
  closeAllPopovers();
  resetSetupState();
  // Switch the viewport straight away (blank canvas + the shared loading veil)
  // so a click on + never leaves the previous session frozen on screen while
  // the backend mints the new one.
  closeSetupOverlay();
  blankGraphCanvas();
  showLoading('creating session…');
  try {
    const row = await postJSON('/api/graph/sessions', { name: null });
    await openTabFor(row.name);
  } catch (err) {
    setStatus(`session create failed: ${err.message}`);
    // The canvas was switched away up front — put the session that was on
    // screen back (the empty-session setup card is re-decided by the loader).
    await loadGraph(state.current, { switching: true });
  } finally {
    hideLoading();
  }
});

document.getElementById('btn-sessions').addEventListener('click', (e) => {
  e.stopPropagation();
  // Clicking ☰ again while the menu is already open closes it.
  const pop = document.getElementById('sess-pop');
  if (pop.classList.contains('show')) {
    closeAllPopovers();
    return;
  }
  pop.classList.add('show');
  positionPop(pop, e.currentTarget);
  renderSessionsMenu();
});

/* ------------------------------------------------------------------------ */
/* stored-sessions menu                                                      */
/* ------------------------------------------------------------------------ */
const $sessSearch = document.getElementById('sess-search');
$sessSearch.addEventListener('input', () => renderSessionsMenu());

async function renderSessionsMenu() {
  const list = document.getElementById('sess-list-all');
  try {
    state.sessions = (await loadSessions());
  } catch (err) {
    list.innerHTML = `<div class="sess-empty">${escapeHtml(err.message)}</div>`;
    return;
  }
  const q = $sessSearch.value.trim().toLowerCase();
  list.innerHTML = '';
  const shown = state.sessions.filter(
    (s) => !q || s.name.toLowerCase().includes(q));
  if (!shown.length) {
    list.innerHTML = '<div class="sess-empty">no sessions</div>';
    return;
  }
  for (const s of shown) {
    const open = state.tabs.includes(s.name);
    const active = s.name === state.current;
    // A session cannot be deleted while it is the ONLY one, or while it is
    // the ONLY open tab (either would leave the user with nothing to view).
    const deleteLocked = state.sessions.length === 1
      || (state.tabs.length === 1 && state.tabs[0] === s.name);
    const item = document.createElement('div');
    item.className = 'sess-item' + (active ? ' active' : '');
    item.innerHTML =
      `<span class="name">${escapeHtml(s.name)}</span>` +
      `<span class="meta">${s.nodes} nodes</span>` +
      `<span class="state-tag${open ? ' open' : ''}">${open ? 'open' : 'hidden'}</span>` +
      `<button class="del" ${deleteLocked ? 'disabled' : ''} title="${
        deleteLocked ? 'Your only session/tab — it cannot be deleted'
                     : 'Delete permanently'}">🗑</button>`;
    item.addEventListener('click', (e) => {
      if (e.target.closest('.del')) return;
      if (!open) {
        state.tabs.push(s.name);
        saveTabs();
        renderTabs();
      }
      closeAllPopovers();
      switchTab(s.name);
    });
    item.querySelector('.del').addEventListener('click', async (e) => {
      e.stopPropagation();
      if (deleteLocked) {           // disabled button, but guard anyway
        showToast('keep at least one session/tab open');
        return;
      }
      // In-page confirmation modal (the same shared .ew-* design as the bulk-
      // expand and Clear All App Data warnings) — never a browser-native popup.
      const proceed = await confirmDeleteSession(s.name);
      if (!proceed) return;         // Esc / Cancel — nothing is deleted
      try {
        await fetchJSON(`/api/graph/sessions/${encodeURIComponent(s.name)}`,
                        { method: 'DELETE' });
        const wasCurrent = state.current === s.name;
        const removedIdx = state.tabs.indexOf(s.name);
        state.tabs = state.tabs.filter((t) => t !== s.name);
        if (wasCurrent) {
          // One tab/session must always stay active: swap to the NEAREST
          // remaining tab (same index = right neighbour, else left) instead
          // of leaving the tab bar with no active entry.
          state.current = nearestRemainingTab(state.tabs, removedIdx);
        }
        saveTabs();
        renderTabs();
        if (wasCurrent && state.current) {
          await loadGraph(state.current, { switching: true });
          syncBackendActive(state.current);
        } else if (wasCurrent) {
          await loadGraph(null);
        }
        await loadSessions();
        renderSessionsMenu();
        showToast(`deleted <b>${escapeHtml(s.name)}</b>`);
      } catch (err) {
        showToast(`delete failed: ${escapeHtml(err.message)}`);
      }
    });
    list.appendChild(item);
  }
}

function openTabFor(name) {
  if (!name) return Promise.resolve(null);
  if (!state.tabs.includes(name)) state.tabs.push(name);
  // The freshly created tab must become the active one immediately (render
  // with the new current BEFORE any async graph load so the highlight flips
  // at once even if the graph fetch is slow).
  state.current = name;
  saveTabs();
  renderTabs();
  syncBackendActive(name);
  // Returns the load promise so callers that own the loading veil (import,
  // restore) can keep it up until the new graph has actually rendered.
  return loadGraph(name, { switching: true });
}

function closeAllPopovers() {
  document.getElementById('sess-pop').classList.remove('show');
}

document.addEventListener('mousedown', (e) => {
  const pop = document.getElementById('sess-pop');
  if (!pop.classList.contains('show')) return;
  if (pop.contains(e.target)) return;
  const btn = document.getElementById('btn-sessions');
  if (btn && btn.contains(e.target)) return;
  pop.classList.remove('show');
});

document.addEventListener('keydown', (e) => {
  // The in-page warning modals (bulk-expand, Clear All App Data, delete
  // session) own the keyboard while they are open: Esc cancels, Enter
  // proceeds. Nothing else (folder browser, settings, S selection mode,
  // popovers) can fire behind them.
  if (expandWarnOpen()) {
    if (e.key === 'Escape') { closeExpandWarning(false); return; }
    if (e.key === 'Enter' || e.key === 'Return') closeExpandWarning(true);
    return;
  }
  if (clearWarnOpen()) {
    if (e.key === 'Escape') { closeClearWarn(false); return; }
    if (e.key === 'Enter' || e.key === 'Return') closeClearWarn(true);
    return;
  }
  if (deleteWarnOpen()) {
    if (e.key === 'Escape') { closeDeleteWarn(false); return; }
    if (e.key === 'Enter' || e.key === 'Return') closeDeleteWarn(true);
    return;
  }
  if (fbOpen()) {
    // The folder browser owns the keyboard while it is open: Esc closes it
    // first, even when it was launched from inside the Settings modal.
    if (e.key === 'Escape') closeFolderBrowser();
    return;
  }
  if (searchOverlayOpen()) {
    // The search overlay owns the keyboard while open: Esc closes it (the
    // input's own keydown handler also does this, but the overlay may lose
    // focus); nothing else behind it reacts.
    if (e.key === 'Escape') closeSearchOverlay();
    return;
  }
  if (settingsOpen()) {
    // The Settings modal owns the keyboard while it is open: Esc closes it,
    // and nothing else (S selection mode, session popovers) can fire behind it.
    if (e.key === 'Escape') closeSettingsModal();
    return;
  }
  if (exportModalOpen()) {
    // Same for the Export popup.
    if (e.key === 'Escape') closeExportModal();
    return;
  }
  if (e.key === 'Escape') {
    closeAllPopovers();
    // Esc closes the track widget first WITHOUT dropping the focus selection
    // (the selection must survive closing the widget); a second Esc (or Esc
    // with no widget open) clears the selection.
    if ($popup.classList.contains('show')) hidePopup();
    else clearFocusSelection();
  }
});

/* ------------------------------------------------------------------------ */
/* popup (node press widget)                                                 */
/* ------------------------------------------------------------------------ */
const $popup = document.getElementById('popup');
let popupTrackId = null;

function showPopup(data, clientPoint) {
  popupTrackId = data.trackId;
  state.popupData = data;

  document.getElementById('popup-title').textContent =
    data.title || data.label || data.trackId;
  document.getElementById('popup-artist').textContent =
    data.artist || 'Unknown artist';

  // artwork: embedded art first, YouTube thumbnail fallback
  const $art = document.getElementById('popup-art');
  $art.src = (data.artworkUrl || data.thumbnail || '');
  $art.onerror = () => { $art.src = data.thumbnail || ''; $art.onerror = null; };

  const rows = widgetRows(data);

  // Actions (symbols only; titles explain on hover). The old node-text copy
  // logic lives here now. Reveal needs a downloaded local file, so it is shown
  // for every track but *locked* when the file isn't downloaded yet. Expand
  // stays on the node's hover button.
  renderPopupBody(rows, widgetActions(data));
  $popup.classList.add('show');

  // place near the pressed node, clamped to the viewport
  const px = Array.isArray(clientPoint) ? clientPoint : [100, 100];
  const x = Math.min(px[0] + 16, window.innerWidth - 300);
  const y = Math.min(px[1] + 12, window.innerHeight - 320);
  placePopup(Math.max(8, x), Math.max(54, y));
}

function widgetRows(d) {
  const stateName = d.state || 'previously_seen';
  const rows = [
    ['state', `<span class="badge ${stateName}">${stateName.replace('_', ' ')}</span>`],
    ['track id', `<span style="font-family:monospace">${d.trackId}</span>`],
  ];
  if (d.artist) rows.push(['artist', d.artist]);
  if (d.source) rows.push(['source', d.source]);
  if (d.genre) rows.push(['genre', d.genre]);
  if (d.file_path) rows.push(['file', d.file_path.split('/').pop()]);
  if (d.downloadedAt) rows.push(['downloaded', d.downloadedAt.slice(0, 10)]);
  return rows;
}

function widgetActions(d) {
  const revealLocked = !d.downloaded;
  return `<button data-act="youtube" title="Open the video on YouTube">▶</button>
     <button data-act="reveal" ${revealLocked ? 'disabled' : ''}
             title="${revealLocked
               ? 'Download the track first — nothing to reveal yet'
               : 'Open the downloaded file in your file manager'}">🗁</button>
     <button data-act="copy" title="Copy artist - title to the clipboard">⎘</button>
     <button data-act="blacklist" class="blacklist${d.blacklisted ? ' active' : ''}"
             title="${d.blacklisted
               ? 'Remove from blacklist'
               : 'Blacklist this track (it will not be recommended again)'}">⊘</button>
     <button data-act="discard" class="discard"
             title="Remove this node from the session — its children are relinked so the branch stays intact (this session only)">🗑</button>`;
}

function renderPopupBody(rows, actions) {
  document.getElementById('popup-body').innerHTML = `
    ${rows.map(([k, v]) =>
      `<div class="row"><span class="k">${k}</span><span class="v">${v}</span></div>`).join('')}
    <div class="actions">${actions}</div>`;
}

function placePopup(x, y) {
  $popup.style.left = `${x}px`;
  $popup.style.top = `${y}px`;
}

function hidePopup() {
  $popup.classList.remove('show');
  popupTrackId = null;
  state.popupData = null;
  // NOTE: closing the widget deliberately does NOT clear the focus selection
  // (`state.selected` / __selected/__linked/__dim). Clicking empty canvas or
  // Escape does that via clearFocusSelection().
}

document.getElementById('popup-close').addEventListener('click', hidePopup);

// --- widget actions ------------------------------------------------------ */

// "Copy artist - track" (same strict formatting as before: the featured-artist
// credits are normalized to "feat." and the title is appended).
function copyFromWidget(d) {
  const title = d.title || d.label || d.trackId;
  const label = d.artist ? `${d.artist} - ${title}`.trim() : title;
  copyText(formatTrackCopy(d), label);
}

// "Reveal" → the backend opens the recorded local file in the OS file manager.
async function revealInFinder(trackId) {
  try {
    const res = await fetchJSON(
      `/api/tracks/${encodeURIComponent(trackId)}/reveal`,
      { method: 'POST' });
    if (res && res.ok) {
      showToast(res.path
        ? `revealing <b>${escapeHtml(res.path.split('/').pop())}</b> in finder`
        : 'revealed in finder');
    } else {
      showToast('reveal failed');
    }
  } catch (err) {
    showToast(`reveal failed: ${escapeHtml(err.message)}`);
  }
}

document.getElementById('popup-body').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  const act = btn.dataset.act;
  const data = state.popupData;
  if (!data) return;
  if (act === 'youtube') {
    window.open(data.watchUrl || `https://www.youtube.com/watch?v=${data.trackId}`,
                '_blank', 'noopener');
  } else if (act === 'reveal') {
    revealInFinder(data.trackId);
  } else if (act === 'copy') {
    copyFromWidget(data);
  } else if (act === 'blacklist') {
    toggleBlacklist(data);
  } else if (act === 'discard') {
    discardNodeFromSession(data);
  }
});

// --- session node removal (discard + graph relinking) -------------------- */

// 🗑 removes the node from the CURRENT session: the backend records the track
// as session-discarded (it will not be recommended again here) and relinks the
// branch — a middle node's children are re-parented onto its parent, a root's
// children become independent roots, and a leaf just disappears with its
// incoming edge. The registry record is untouched.
async function discardNodeFromSession(d) {
  if (!d || !d.trackId) return;
  if (state.expanding.has(d.trackId)) return;   // don't fight an in-flight expand
  const label = d.title || d.label || d.trackId;
  state.expanding.add(d.trackId);
  hidePopup();
  // The node is about to leave the graph: drop the transient per-node state
  // that points at it so nothing (hover fade, expand button, multi-select)
  // keeps querying a node that no longer exists.
  if (state.hovered === d.trackId) state.hovered = null;
  if (state.expandFor === d.trackId) { state.expandFor = null; cancelExpandHide(); }
  state.multiSelected.delete(d.trackId);
  setStatus(`removing “${label}”…`);
  try {
    const payload = await postJSON('/api/graph/discard', {
      track_ids: [d.trackId],
      session: state.current,
    });
    // Relinking happens in place, so keep the camera (no re-fit jump).
    applyGraphData(payload, { fit: false });
    updateSelectionBar();
    showToast(`removed <b>${escapeHtml(label)}</b> from the session`);
    setStatus('');
  } catch (err) {
    showToast(`remove failed: ${escapeHtml(err.message)}`);
    setStatus('');
  } finally {
    state.expanding.delete(d.trackId);
  }
}

// --- blacklist toggle (persistent) -------------------------------------- */

// The registry is the source of truth, so the toggle survives closing and
// reopening the widget: the ⛔ button reflects `data.blacklisted` (set from the
// backend payload every time the widget opens) and flipping the state updates
// the DB via the existing /state endpoint, then re-renders the widget in place.
async function toggleBlacklist(d) {
  if (!d || !d.trackId) return;
  const restoring = d.blacklisted;
  const target = restoring
    ? (d.file_path ? 'downloaded' : 'previously_seen')
    : 'blacklisted';
  try {
    const track = await postJSON(
      `/api/tracks/${encodeURIComponent(d.trackId)}/state`,
      { state: target });
    const newState = track.state || target;
    d.state = newState;
    d.blacklisted = newState === 'blacklisted';
    d.downloaded = newState === 'downloaded';
    refreshWidget(d);
    // keep the node's border colour in sync with the registry state (if the
    // track is a node in the current graph — getElementData throws for ids
    // that aren't, so guard it: the registry change is already persisted).
    updateNodeData(d.trackId, { state: newState, blacklisted: d.blacklisted,
                                downloaded: d.downloaded });
    showToast(restoring
      ? `unblacklisted <b>${escapeHtml(d.trackId)}</b>`
      : `blacklisted <b>${escapeHtml(d.trackId)}</b>`);
  } catch (err) {
    showToast(`blacklist failed: ${escapeHtml(err.message)}`);
  }
}

// Re-render the widget's rows + buttons from the (possibly updated) data.
function refreshWidget(d) {
  if (!$popup.classList.contains('show') || !d) return;
  document.getElementById('popup-title').textContent =
    d.title || d.label || d.trackId;
  document.getElementById('popup-artist').textContent =
    d.artist || 'Unknown artist';
  renderPopupBody(widgetRows(d), widgetActions(d));
}

/* draggable popup by its header */
(() => {
  const head = document.getElementById('popup-head');
  let dragging = null;
  head.addEventListener('mousedown', (e) => {
    if (e.target.tagName === 'BUTTON' || e.target.tagName === 'IMG') return;
    dragging = {
      dx: e.clientX - parseFloat($popup.style.left || 0),
      dy: e.clientY - parseFloat($popup.style.top || 0),
    };
    e.preventDefault();
  });
  window.addEventListener('mousemove', (e) => {
    if (!dragging) return;
    placePopup(e.clientX - dragging.dx, e.clientY - dragging.dy);
  });
  window.addEventListener('mouseup', () => { dragging = null; });
})();

/* ------------------------------------------------------------------------ */
/* node interactions: copy hitboxes, hover expand button, popup              */
/* ------------------------------------------------------------------------ */
function subShapeIntent(evt) {
  // Walk the clicked G element up its parent chain; our upserted groups carry
  // classNames matching the upsert keys ('title', 'artist',
  // 'expandbtn', 'artwork', ...).
  let el = evt.originalTarget || evt.target;
  for (let i = 0; el && i < 6; i++, el = el.parent) {
    const cls = (el.className !== undefined && el.className !== null)
      ? String(el.className) : '';
    // Skip generic/leaf shapes so we keep climbing to the semantic element
    // (e.g. GBadge renders its text/background as a 'label' child of the
    // 'expandbtn' group).
    if (!cls || cls === 'text' || cls === 'rect' || cls === 'image'
        || cls === 'key' || cls === 'background' || cls === 'label'
        || cls === 'badge') continue;
    return cls;
  }
  return '';
}

// The hover-revealed Expand button is drawn just OUTSIDE the card's right edge
// (see drawExpandShape), so "the cursor is still on this node" spans two
// regions: the card AND the button. G6's node hover/leave events are
// bounds-based and disagree with each other when the pointer crosses between
// the two, which is why the button used to vanish when the cursor moved from
// the button back onto the card. Track the union ourselves instead.
//
// EXPAND_BTN_ZONE_W: how far past the card's right edge the button can reach
// in world px (x = NODE_W/2 + 6, background up to 84px wide → 6 + 42 = 48,
// plus a little slack for the hover/press grow).
const EXPAND_BTN_ZONE_W = 56;

// Is (px, py) in CLIENT coordinates over the node's card OR its expand button?
function pointOverNodeZone(id, px, py) {
  try {
    const pos = graph.getElementPosition(id);
    if (!pos) return false;
    const lr = graph.getClientByCanvas([pos[0] - NODE_W / 2, pos[1]])[0];
    const rr = graph.getClientByCanvas([pos[0] + NODE_W / 2, pos[1]])[0];
    const br = graph.getClientByCanvas(
      [pos[0] + NODE_W / 2 + EXPAND_BTN_ZONE_W, pos[1]])[0];
    const tb = graph.getClientByCanvas([pos[0], pos[1] - NODE_H / 2])[1];
    const bb = graph.getClientByCanvas([pos[0], pos[1] + NODE_H / 2])[1];
    const left = Math.min(lr, rr);
    const right = Math.max(rr, br);        // card edge extended by the button
    const top = Math.min(tb, bb), bottom = Math.max(tb, bb);
    return px >= left && px <= right && py >= top && py <= bottom;
  } catch { return false; }
}

function cursorOverNode(id, evt) {
  const p = (evt && (evt.client || evt.viewport)) || null;
  if (!p) return false;
  const [px, py] = eventPoint(p);
  return pointOverNodeZone(id, px, py);
}

// Make a node's Expand button visible again (fade in from wherever it is now).
// No-op while a fade-in for the same node is already running, so a stream of
// pointermove events cannot keep restarting the animation.
function revealExpandButton(nodeId) {
  if (!nodeId) return;
  state.expandFor = nodeId;
  const running = btnFadeTargets.get(nodeId);
  if (running === 1) return;
  const el = graph.context && graph.context.element
    && graph.context.element.elementMap
    ? graph.context.element.elementMap[nodeId] : null;
  const badge = el && el.shapeMap ? el.shapeMap.expandbtn : null;
  const cur = badge && badge.style && typeof badge.style.opacity === 'number'
    ? badge.style.opacity : 0;
  if (cur >= 0.999 && running === undefined) return;   // already fully shown
  fadeBtn(nodeId, cur, 1);
}

function nodeHover(id, on, evt) {
  if (!id) return;
  let datum = null;
  try { datum = graph.getElementData(id); } catch { datum = null; }
  if (!datum || !datum.data) return;
  if (on) {
    state.hovered = id;
    cancelExpandHide();
    // a fresh hover on a different node fades that node's button out first
    if (state.expandFor && state.expandFor !== id) {
      const prev = state.expandFor;
      state.expandFor = null;
      fadeBtn(prev, 1, 0);
    }
    state.expandFor = id;
    // Fade THIS button in from its current opacity: a brand-new button starts
    // at 0 (so no frame ever paints it at full opacity first — that was the
    // flicker) while an already-visible one is left alone.
    revealExpandButton(id);
  } else {
    // Leaving a node: keep its expand button visible (expandFor) so the user
    // can still click it. G6 fires node:pointerleave the moment the cursor
    // moves onto the button (it protrudes outside the node's hover bounds);
    // without this the button hides and the click lands on the canvas.
    // The button then fades out after a short grace period (scheduleExpandHide)
    // unless the cursor moves back onto it (see the badge mouseenter handler).
    if (state.hovered === id) state.hovered = null;
    // A spurious leave (button → card) keeps the cursor over the node, so keep
    // the button up instead of hiding it.
    if (cursorOverNode(id, evt)) {
      state.expandFor = id;
      cancelExpandHide();
      return;
    }
    if (state.expandFor !== id) state.expandFor = id;
    scheduleExpandHide(id);
  }
}

// Pointer tracking for the expand button, independent of G6's bounds-based
// hover events: the button stays visible while the cursor is anywhere over the
// card OR the button zone, and only hides after leaving BOTH. Runs on the
// document in the BUBBLE phase so G6's own shape handlers (which may schedule
// a hide on mouseleave) are already done and this decision wins.
document.addEventListener('pointermove', (e) => {
  const id = state.hovered || state.expandFor;
  if (!id) return;
  if (state.expanding.has(id)) return;         // keep the spinner up
  if (pointOverNodeZone(id, e.clientX, e.clientY)) {
    cancelExpandHide();
    revealExpandButton(id);
  } else if (state.expandFor === id) {
    scheduleExpandHide(id);
  }
}, { passive: true });

// Cursor left the window entirely: hide like a normal leave.
document.addEventListener('pointerleave', () => {
  if (state.expandFor) scheduleExpandHide(state.expandFor);
});

/* -------------------------------------------------------------------------- */
/* expand button auto-hide (fades out shortly after the cursor leaves a node)  */
/* -------------------------------------------------------------------------- */
function cancelExpandHide() {
  if (state.expandHideTimer) {
    clearTimeout(state.expandHideTimer);
    state.expandHideTimer = null;
  }
}

// Which fade (0 = hiding, 1 = showing) is currently animating for a node.
// A newer fade for the same node supersedes the running one (see fadeBtn), and
// revealExpandButton() uses this to avoid restarting a fade-in on every
// pointermove.
const btnFadeTargets = new Map();
const fadeToken = new Map();

// Fade a node's expand button in/out by writing a temporary `__btnOpacity`
// field into its data and re-rendering each frame. (G6 in this build only
// repaints a shape when its node re-renders — neither shape.animate() nor
// setting style.opacity directly is enough — so the fade must go through
// updateNodeData + render to be visible and to leave the button hidden.)
function fadeBtn(nodeId, from, to, ms = 140) {
  // On a large graph every animation frame is a full-scene redraw; snapping
  // the expand button in/out keeps hovering cheap and responsive.
  if (state.nodeCount > 120) {
    btnFadeTargets.delete(nodeId);
    updateNodeData(nodeId, { __btnOpacity: to === 0 ? null : to });
    return;
  }
  // Token supersedes any fade still running for this node, so two competing
  // fades can never fight over the same button.
  const token = (fadeToken.get(nodeId) || 0) + 1;
  fadeToken.set(nodeId, token);
  btnFadeTargets.set(nodeId, to > 0 ? 1 : 0);
  const start = performance.now();
  // Apply the starting opacity NOW, synchronously, so no render/paint ever shows
  // the button at an intermediate/full value before the animation begins (this
  // was the visible flicker: the button flashed at opacity 1, then faded in).
  updateNodeData(nodeId, { __btnOpacity: from });
  function frame(now) {
    if (fadeToken.get(nodeId) !== token) return;   // superseded
    let datum;
    // getElementData THROWS for an id that left the graph (e.g. the node was
    // discarded while its button was fading) — treat it as "button gone".
    try { datum = graph.getElementData(nodeId); } catch { datum = null; }
    if (!datum || !datum.data) { btnFadeTargets.delete(nodeId); return; }
    const t = Math.min(1, (now - start) / ms);
    const ease = t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2; // easeInOut
    const op = from + (to - from) * ease;
    graph.updateNodeData([{ id: nodeId, data: { ...datum.data, __btnOpacity: op } }]);
    graph.draw();
    if (t < 1) {
      requestAnimationFrame(frame);
    } else {
      btnFadeTargets.delete(nodeId);
      // Strip the transient field: G6's updateNodeData MERGES data objects, so
      // assigning undefined/removing the key from the payload never deletes the
      // old value — write `null` sentinel instead (all readers test typeof number).
      let d2;
      try { d2 = graph.getElementData(nodeId); } catch { d2 = null; }
      if (d2 && d2.data) {
        graph.updateNodeData([{ id: nodeId,
          data: { ...d2.data, __btnOpacity: null } }]);
        graph.draw();
      }
    }
  }
  requestAnimationFrame(frame);
}

// Keep a node's expand button visible for `delay` ms after the cursor leaves,
// then fade it out. The badge's own `mouseenter` cancels this (cancelExpandHide)
// so the button never disappears from under the pointer while you reach for it.
function scheduleExpandHide(nodeId, delay = 150) {
  cancelExpandHide();
  state.expandHideTimer = setTimeout(() => {
    state.expandHideTimer = null;
    if (state.expandFor !== nodeId) return;   // superseded by another node
    // never hide the "Expanding…" spinner while a request is in flight — leave
    // that state visible until the expansion finishes (expandNode clears it).
    if (state.expanding.has(nodeId)) {
      state.expandFor = null;                  // spinner is shown via `loading`
      return;
    }
    state.expandFor = null;
    fadeBtn(nodeId, 1, 0);                    // fade the button out
  }, delay);
}

// Focus selection (plain left click, NOT the selection tool). Marks ONE node
// as selected (`__selected`) and every node linked to it by an edge
// (`__linked` — highlighted but NOT selected), turns the incident edges blue
// + dashed (`__focus`), and fades all remaining nodes/edges into the
// background (`__dim` — outline and state-colour frame stay recognisable).
// The selection is independent of the widget: closing the widget keeps it.
// (`d.__selected` is read by getKeyStyle; toggling it requires re-rendering
// the node, so all flag changes go through the batched applyFocusVisuals.)
function setSelected(nodeId) {
  state.selected = nodeId || null;
  applyFocusVisuals();
}

function clearFocusSelection() {
  hidePopup();
  if (state.selected == null) return;
  state.selected = null;
  applyFocusVisuals();
}

// One batched repaint: compute the one-hop linked set of `state.selected`,
// stamp flags on every node + edge that changed, and draw once.
function applyFocusVisuals() {
  let data = {};
  try { data = graph.getData() || {}; } catch { return; }
  const nodes = data.nodes || [];
  const edges = data.edges || [];
  const sel = state.selected && nodes.some((n) => n.id === state.selected)
    ? state.selected : null;
  if (!sel && state.selected) state.selected = null;

  const linked = new Set();
  if (sel) {
    for (const e of edges) {
      if (e.source === sel && e.target !== sel) linked.add(e.target);
      else if (e.target === sel && e.source !== sel) linked.add(e.source);
    }
  }

  const nodePatches = [];
  for (const n of nodes) {
    const d = (n && n.data) || {};
    const isSel = !!sel && n.id === sel;
    const isLinked = linked.has(n.id);
    // Nodes picked by the selection tool stay clearly visible regardless of
    // the focus selection (their violet highlight/check badge must read).
    const isDim = !!sel && !isSel && !isLinked
      && !state.multiSelected.has(n.id);
    if (!!d.__selected === isSel && !!d.__linked === isLinked
        && !!d.__dim === isDim) continue;
    nodePatches.push({ id: n.id,
      data: { __selected: isSel, __linked: isLinked, __dim: isDim },
      // Layering while a focus selection is active: dimmed background nodes
      // (z=0) < focused blue links (edge z=1) < selected/linked nodes (z=2).
      // That keeps the dashed links ON TOP of the faded background cards
      // instead of being covered by them, while the highlighted nodes still
      // sit above the links.
      style: { ...((graph.getElementData(n.id) || {}).style || {}),
        zIndex: (isSel || isLinked
          || state.multiSelected.has(n.id)) ? 2 : 0 } });
  }
  const edgePatches = [];
  for (const e of edges) {
    if (!e || !e.id) continue;
    const d = e.data || {};
    const isFocus = !!sel && (e.source === sel || e.target === sel);
    const isDim = !!sel && !isFocus;
    if (!!d.__focus === isFocus && !!d.__dim === isDim) continue;
    edgePatches.push({ id: e.id,
      data: { __focus: isFocus, __dim: isDim },
      style: { ...((graph.getElementData(e.id) || {}).style || {}),
        zIndex: isFocus ? 1 : -1 } });
  }
  try {
    if (nodePatches.length) graph.updateNodeData(nodePatches);
    if (edgePatches.length) graph.updateEdgeData(edgePatches);
    if (nodePatches.length || edgePatches.length) {
      graph.draw();
      // G6 v5 processes edge datum updates into the element styles on the
      // following draw; one more keeps `updateEdgeData` visually immediate.
      if (edgePatches.length) graph.draw();
    }
  } catch { /* never let a transient repaint break interaction */ }
}

// One-hop linked node ids of `nodeId` in the current graph (neighbours via
// any edge, incoming or outgoing) — the "all the linked nodes" for A.
function linkedNodeIds(nodeId) {
  const out = new Set();
  if (!nodeId) return out;
  let data = {};
  try { data = graph.getData() || {}; } catch { return out; }
  for (const e of (data.edges || [])) {
    if (e.source === nodeId && e.target !== nodeId) out.add(e.target);
    else if (e.target === nodeId && e.source !== nodeId) out.add(e.source);
  }
  return out;
}

/* ------------------------------------------------------------------------ */
/* multi-select mode (S hotkey): selection state + bottom action bar         */
/* ------------------------------------------------------------------------ */
// True while the user is typing in a field (search bars, tab rename, session/
// link/empty inputs): the S hotkey must never fire then.
function editingActiveElement() {
  const el = document.activeElement;
  if (!el) return false;
  const tag = el.tagName || '';
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT'
    || el.isContentEditable;
}

// Reflect mode + counter + button availability in the floating pill
// (#sel-float). The pill is visible only while the selection tool is ON (S
// toggles it, so the second S push always folds it — even with a live
// selection active); the actions show while the tool is up.
function updateSelectionBar() {
  const n = state.multiSelected.size;
  const floatEl = document.getElementById('sel-float');
  floatEl.classList.toggle('active', state.selectionMode);
  document.getElementById('sel-counter').textContent = n;
  document.getElementById('sel-add').disabled = n === 0;
  const expBtn = document.getElementById('sel-expand');
  expBtn.disabled = n === 0 || state.expandingAll;
  const expLabel = document.getElementById('sel-expand-label');
  if (expLabel) {
    expLabel.textContent = state.expandingAll ? 'Expanding…' : 'Expand nodes';
  }
  expBtn.title = state.expandingAll
    ? 'Expansion in progress — wait for it to finish'
    : 'Expand the selected nodes (each generates the branching count from Settings)';
  document.getElementById('sel-clear').disabled = n === 0;
  // Corner bubbles: how many tracks would really be queued (eligible only) and
  // how many nodes the bulk Expand would work on (every selected node).
  const selectedIds = [...state.multiSelected];
  const queueCount = selectedIds.filter(isQueueableTrack).length;
  const expandCountN = selectedIds.length;
  const addBump = document.getElementById('sel-add-n');
  const expBump = document.getElementById('sel-expand-n');
  if (addBump) {
    addBump.textContent = `+${queueCount}`;
    addBump.classList.toggle('show', n > 0);
  }
  if (expBump) {
    expBump.textContent = `+${expandCountN}`;
    expBump.classList.toggle('show', n > 0);
  }
  document.getElementById('sf-actions').style.display =
    state.selectionMode ? '' : 'none';
  updateFloatVisibility();
}

// The pill is ONLY shown while the selection tool is on. Folding the tool
// (second S push) hides it cleanly and INSTANTLY (via `display:none`): the old
// code kept it visible while anything was selected, so the tool couldn't be
// folded, and the opacity-fade-out left a lingering "0 nodes selected" panel
// under the closing animation. Selected-node highlights stay on the graph
// itself either way.
function updateFloatVisibility() {
  const el = document.getElementById('sel-float');
  const show = state.selectionMode;
  el.classList.toggle('hidden', !show);   // display:none — no fade residue
  el.classList.toggle('visible', show);   // fades in when S first opens it
}

function toggleSelectionMode() {
  state.selectionMode = !state.selectionMode;
  updateSelectionBar();
  // no toast: the floating selection pill already shows the mode (active state)
}

// Stamp/unstamp the violet __multi visual on one node.
function applyMultiSelectVisual(nodeId) {
  updateNodeData(nodeId, { __multi: state.multiSelected.has(nodeId) });
}

// Re-stamp __multi on the current graph after any data reload (setData clears
// the transient flags). Batched into one update + one draw: selecting hundreds
// of nodes must never trigger hundreds of full graph redraws.
function applyMultiSelectionFlags() {
  const patches = [];
  for (const id of state.multiSelected) {
    const datum = nodeDatum(id);
    if (datum && datum.data && !datum.data.__multi) {
      patches.push({ id, data: { __multi: true } });
    }
  }
  if (patches.length) {
    graph.updateNodeData(patches);
    graph.draw();
  }
}

// Re-stamp __queued ("in download queue") on every relevant node, and clear it
// from nodes that have left the queue since the last sweep. Uses
// state.queueFlagged to remember which nodes carried the flag so no stale
// badge survives a queue-row removal. Batched (one draw for many changes).
function applyQueueFlags() {
  const patches = [];
  for (const id of state.queueIds) {
    const datum = nodeDatum(id);
    if (datum && datum.data && !datum.data.__queued) {
      patches.push({ id, data: { __queued: true } });
    }
  }
  for (const id of state.queueFlagged) {
    if (!state.queueIds.has(id)) {
      const datum = nodeDatum(id);
      if (datum && datum.data && datum.data.__queued) {
        patches.push({ id, data: { __queued: false } });
      }
    }
  }
  state.queueFlagged = new Set(state.queueIds);
  if (patches.length) {
    graph.updateNodeData(patches);
    graph.draw();
  }
}

// Click-in-selection-mode: toggle membership. EVERY node can be selected —
// including downloaded, blacklisted and in-queue nodes — so the selection can
// drive Expand on anything. Queue eligibility is enforced when enqueueing
// (only not-yet-downloaded, non-blacklisted tracks are actually queued).
function toggleMultiSelect(nodeId) {
  if (state.multiSelected.has(nodeId)) {
    state.multiSelected.delete(nodeId);
  } else {
    state.multiSelected.add(nodeId);
  }
  applyMultiSelectVisual(nodeId);
  applyFocusVisuals();      // multi-selected nodes stay un-dimmed
  updateSelectionBar();
}

// A hotkey. With a focus selection active (plain left-clicked node, indicated
// by __selected + linked highlights), selects the node itself plus ALL its
// linked neighbours (one hop via any edge) — the "select all that is linked"
// workflow. Without a focus selection it selects every node on the graph
// (so downloaded nodes can be selected and bulk-expanded too). Existing
// membership is preserved; already-selected nodes aren't counted again.
function selectAllAvailable() {
  const nodes = (graph.getData().nodes) || [];
  const focusId = state.selected
    && nodes.some((n) => n.id === state.selected) ? state.selected : null;
  let targetIds;
  if (focusId) {
    targetIds = new Set([focusId, ...linkedNodeIds(focusId)]);
  } else {
    targetIds = new Set(nodes.map((n) => n && n.id).filter(Boolean));
  }
  // Keep only ids present on the current graph. Blacklisted nodes are NEVER
  // picked up by the A shortcut (manual click in selection mode still works).
  const present = new Set(nodes.map((n) => n && n.id).filter(Boolean));
  let added = 0;
  for (const id of targetIds) {
    if (!present.has(id)) continue;
    const datum = nodeDatum(id);
    const d = (datum && datum.data) || {};
    if (d.blacklisted || d.state === 'blacklisted') continue;
    if (state.multiSelected.has(id)) continue;
    state.multiSelected.add(id);
    added++;
  }
  if (added > 0) {
    // Selecting makes the selection tool immediately relevant: enable the
    // mode so the violet highlights are visible and clicking a node toggles
    // it off again.
    state.selectionMode = true;
    showToast(focusId
      ? `selected <b>${added}</b> linked node(s) around the focused node`
      : `selected <b>${added}</b> node(s)`);
  }
  applyMultiSelectionFlags(); // one batched update + draw for every new node
  applyFocusVisuals();       // multi-selected nodes stay un-dimmed
  updateSelectionBar();
}

function clearMultiSelection() {
  const ids = [...state.multiSelected];
  state.multiSelected.clear();
  const patches = [];
  for (const id of ids) {
    const datum = nodeDatum(id);
    if (datum && datum.data && datum.data.__multi) {
      patches.push({ id, data: { __multi: false } });
    }
  }
  if (patches.length) {
    graph.updateNodeData(patches);
    graph.draw();
  }
  applyFocusVisuals();       // nodes that are no longer multi-selected re-dim
  updateSelectionBar();
}

// The track ids the D/E hotkeys act on: the multi-selection when there is
// one, otherwise the node whose track widget is open (so D/E work on a single
// node right from its popup too). Empty when neither exists.
function currentTargetIds() {
  if (state.multiSelected.size) return [...state.multiSelected];
  if (popupTrackId && $popup.classList.contains('show')) return [popupTrackId];
  return [];
}

// Can this node be queued for download? ONLY tracks not already downloaded,
// not blacklisted and not currently active (pending/downloading) in the
// queue. Selection itself is unrestricted — this gate only applies when
// enqueueing (D / Add to Queue).
function isQueueableTrack(id) {
  let datum;
  try { datum = graph.getElementData(id); } catch { return false; }
  const d = (datum && datum.data) || {};
  if (d.downloaded || d.state === 'downloaded') return false;
  if (d.blacklisted || d.state === 'blacklisted') return false;
  if (state.queueIds.has(id) || state.queueIds.has(d.trackId)) return false;
  return true;
}

async function addSelectionToQueue() {
  const ids = currentTargetIds();
  if (!ids.length) return;
  const actedOnSelection = state.multiSelected.size > 0;
  // Every node can be selected, but only non-downloaded / non-blacklisted /
  // not-already-queued tracks can actually be sent to the download queue.
  const queueIds = ids.filter(isQueueableTrack);
  let skippedLocal = ids.length - queueIds.length;
  if (!queueIds.length) {
    showToast(skippedLocal
      ? `nothing queued — <b>${skippedLocal}</b> selected track(s) are `
        + 'downloaded, blacklisted or already queued'
      : 'nothing to queue');
    if (actedOnSelection) clearMultiSelection();
    return;
  }
  try {
    const res = await postJSON('/api/downloads/queue',
                               { track_ids: queueIds });
    const added = res.added || 0;
    const skipped = (res.skipped_downloaded || 0)
      + (res.already_queued || 0) + skippedLocal;
    showToast(`queued <b>${added}</b> track(s)` +
              (skipped ? ` · ${skipped} skipped` : ''));
    refreshQueue();       // the queue panel should list them right away
  } catch (err) {
    showToast(`queue failed: ${escapeHtml(err.message)}`);
  }
  if (actedOnSelection) clearMultiSelection();   // spec: enqueue clears selection
}

// ------------------------------------------------------------------------ //
// bulk expand (E hotkey + "Expand nodes" button) + confirmation warning      //
// ------------------------------------------------------------------------ //
let expandWarnCallback = null;

function expandWarnOpen() {
  return document.getElementById('expand-warn').classList.contains('show');
}

// Open the bulk-expand confirmation. Resolves `true` when the user proceeds
// (Enter / the Expand button), `false` when they cancel (Esc / Cancel /
// clicking the backdrop).
function confirmExpandWarning(count, branches) {
  return new Promise((resolve) => {
    document.getElementById('ew-count').textContent = count;
    document.getElementById('ew-branches').textContent = branches;
    // The button shows how many nodes the expansion would introduce:
    // selected nodes × branching count per node.
    document.getElementById('ew-ok').textContent =
      `Expand +${count * branches} nodes`;
    document.getElementById('expand-warn').classList.add('show');
    document.getElementById('expand-warn-backdrop').classList.add('show');
    expandWarnCallback = resolve;
  });
}

function closeExpandWarning(proceed) {
  document.getElementById('expand-warn').classList.remove('show');
  document.getElementById('expand-warn-backdrop').classList.remove('show');
  if (expandWarnCallback) {
    expandWarnCallback(Boolean(proceed));
    expandWarnCallback = null;
  }
}

// Expand every selected node, using the Node Expansion branching_count from
// Settings. When the batch is at/over the warning threshold (and the warning
// is enabled), ask first: Enter proceeds, Esc cancels. While a bulk expansion
// is running, re-invoking it (E spam / button clicks) is a no-op and the
// "Expand nodes" button turns into "Expanding…".
async function expandSelectionNodes() {
  if (state.expandingAll) return;         // already running — no re-trigger
  const ids = currentTargetIds();
  if (!ids.length) return;
  state.expandingAll = true;
  updateSelectionBar();                   // button -> "Expanding…"
  try {
    const count = expandCount();
    if (expandWarningEnabled() && ids.length >= expandWarningThreshold()) {
      const proceed = await confirmExpandWarning(ids.length, count);
      if (!proceed) return;               // Esc — nothing is expanded
    }
    for (const id of ids) {
      await expandNode(id, count);
    }
  } finally {
    state.expandingAll = false;
    updateSelectionBar();                 // button -> "Expand nodes"
  }
}

document.getElementById('sel-add').addEventListener('click', addSelectionToQueue);
document.getElementById('sel-expand').addEventListener('click', expandSelectionNodes);
document.getElementById('sel-clear').addEventListener('click', clearMultiSelection);
document.getElementById('sel-toggle').addEventListener('click', toggleSelectionMode);
document.getElementById('ew-ok').addEventListener('click', () => closeExpandWarning(true));
document.getElementById('ew-cancel').addEventListener('click', () => closeExpandWarning(false));
document.getElementById('expand-warn-backdrop')
  .addEventListener('mousedown', () => closeExpandWarning(false));

// Camera "focus" (F): fit the view back onto EVERY node and move the camera to
// them, so the user can never get lost when the canvas has drifted somewhere.
// `fitView` re-runs the same fit-to-content policy the graph uses on load
// (autoFit: 'view') — it scales and re-centers on the whole graph in one step.
// No-op on an empty graph (there is nothing to fit, and autoFit on zero nodes
// is undefined).
//
// Camera moves are ANIMATED (ease-in-out drift) instead of teleporting — both
// here and for the ctrl+f search jump. The shared tween plumbing lives in
// `animateCameraTo` / `focusNodeWithCamera` below; this fit path simply asks
// G6's own fitView to run with a temporary animation option. All camera
// animations share one sequence token so a newer move's "restore the graph
// animation option" can never be clobbered by an older, interrupted one.
const CAMERA_ANIM_MS = 560;
const CAMERA_EASING = 'ease-in-out-cubic';
// Never zoom a focused node below this (if the canvas is zoomed far out, a
// searched node would otherwise still be a speck when centered).
const FOCUS_MIN_ZOOM = 0.9;
// The Graph is constructed with animation:false; G6 ignores per-call animation
// objects unless the graph-level option is set, so camera moves temporarily
// enable it and restore this base in a finally.
const GRAPH_ANIMATION_BASE = graph.getOptions().animation;
let cameraAnimSeq = 0;

function animateCameraTo(target, {
  duration = CAMERA_ANIM_MS, easing = CAMERA_EASING,
} = {}) {
  if (!target) return Promise.resolve();
  const seq = ++cameraAnimSeq;
  const z = graph.getZoom();
  const [cx, cy] = graph.getCanvasCenter();
  // G6's absolute translate vector is expressed against the CURRENT zoom
  // (getTranslateOptions): canvas centre - translate/zoom = camera centre.
  const translate = [(cx - (target.x || 0)) * z, (cy - (target.y || 0)) * z];
  const scale = target.zoom == null ? z : target.zoom;
  graph.setOptions({ animation: { duration, easing } });
  const vp = graph.context && graph.context.viewport;
  let done;
  try {
    if (vp && typeof vp.transform === 'function') {
      done = vp.transform({ mode: 'absolute', translate, scale },
                          { duration, easing });
    } else {
      // Minimal fallback (no viewport handle): move without animation.
      graph.translateTo([translate[0], translate[1]]);
      graph.zoomTo(scale);
      done = Promise.resolve();
    }
  } catch {
    done = Promise.resolve();
  }
  return Promise.resolve(done).catch(() => {}).finally(() => {
    if (seq === cameraAnimSeq) {
      graph.setOptions({ animation: GRAPH_ANIMATION_BASE });
    }
  });
}

// Center the camera on one node with a smooth drift (search result focus).
// Zooms in to FOCUS_MIN_ZOOM when the canvas is zoomed out further than that
// (otherwise the found node would still be unreadable); a user who is already
// zoomed in keeps their zoom. Also highlights the node via the shared
// selected-accent (`setSelected`).
function focusNodeWithCamera(nodeId) {
  let pos = null;
  try { pos = graph.getElementPosition(nodeId); } catch { pos = null; }
  if (!pos || !Number.isFinite(Number(pos[0]))) return Promise.resolve();
  if (graph.getElementData(nodeId)) setSelected(nodeId);
  const zoom = Math.max(Number(graph.getZoom()) || 1, FOCUS_MIN_ZOOM);
  return animateCameraTo({ x: pos[0], y: pos[1], zoom });
}

function focusAllNodes() {
  hidePopup();
  closeAllPopovers();
  const data = graph.getData();
  if (!(data.nodes || []).length) return;   // empty graph — nothing to focus
  const seq = ++cameraAnimSeq;
  graph.setOptions({
    animation: { duration: CAMERA_ANIM_MS, easing: CAMERA_EASING },
  });
  let done;
  try {
    done = graph.fitView({ when: 'always', direction: 'both' },
                         { duration: CAMERA_ANIM_MS, easing: CAMERA_EASING });
  } catch {
    done = Promise.resolve();
  }
  Promise.resolve(done).catch(() => {}).finally(() => {
    if (seq === cameraAnimSeq) {
      graph.setOptions({ animation: GRAPH_ANIMATION_BASE });
    }
  });
}

/* ------------------------------------------------------------------------ */
/* ctrl+f search overlay                                                     */
/* A macOS-style frosted glass bar centered over the canvas. It searches the  */
/* nodes ALREADY on the current graph (title / artist) — the point is finding */
/* a node the user cannot spot by dragging the canvas, not importing new      */
/* music (that's the setup overlay's library picker, /api/library/tracks).    */
/* ALL matches are ranked (searchGraphNodes in app.helpers.js); the list     */
/* shows ~5 rows at once and scrolls for the rest. ArrowUp/Down moves the     */
/* highlight (scrolling it into view), Enter or a click focuses the node with */
/* the smooth camera drift, Esc or clicking outside the bar closes it.        */
/* ------------------------------------------------------------------------ */
const $searchOverlay = document.getElementById('search-overlay');
const $searchBar = document.getElementById('search-bar');
const $searchInput = document.getElementById('search-input');
const $searchList = document.getElementById('search-list');
const searchState = { open: false, results: [], active: -1 };

function searchOverlayOpen() {
  return searchState.open;
}

function searchNodeRecords() {
  let data = {};
  try { data = graph.getData() || {}; } catch { data = {}; }
  return data.nodes || [];
}

function renderSearchResults() {
  const nodes = searchNodeRecords();
  // app.helpers.js is cache-busted automatically by the server now, but stay
  // defensive: a stale helper bundle must never kill the search overlay.
  const rank = (typeof searchGraphNodes === 'function')
    ? searchGraphNodes
    : (recs, q) => (recs || []).filter((r) => {
      const t = String(((r || {}).data || r).title || '').toLowerCase();
      const a = String(((r || {}).data || r).artist || '').toLowerCase();
      const n = String(q || '').trim().toLowerCase();
      return n && (t.includes(n) || a.includes(n));
    });
  searchState.results = rank(nodes, $searchInput.value);
  if (searchState.active >= searchState.results.length) searchState.active = 0;
  if (!searchState.results.length && searchState.active < 0) {
    searchState.active = -1;
  }
  $searchList.innerHTML = '';
  const query = ($searchInput.value || '').trim();
  if (!query) return;                     // empty bar — show no list at all
  if (!searchState.results.length) {
    const empty = document.createElement('div');
    empty.className = 'sb-empty';
    empty.textContent = 'no matching nodes on this graph';
    $searchList.appendChild(empty);
    return;
  }
  searchState.results.forEach((rec, i) => {
    const d = (rec && rec.data) || {};
    const item = document.createElement('div');
    item.className = 'sb-item' + (i === searchState.active ? ' active' : '');
    item.dataset.idx = String(i);
    const src = d.artworkUrl || d.thumbnail || '';
    if (src) {
      const img = document.createElement('img');
      img.className = 'art';
      img.alt = '';
      img.src = src;
      img.onerror = () => { img.style.visibility = 'hidden'; };
      item.appendChild(img);
    }
    const text = document.createElement('div');
    text.className = 't';
    const tt = document.createElement('div');
    tt.className = 'tt';
    tt.textContent = d.title || d.label || rec.id || '';
    const ar = document.createElement('div');
    ar.className = 'ar';
    ar.textContent = d.artist || '';
    text.appendChild(tt);
    text.appendChild(ar);
    item.appendChild(text);
    const st = String(d.state || 'previously_seen');
    if (['downloaded', 'previously_seen', 'blacklisted'].includes(st)) {
      const chip = document.createElement('span');
      chip.className = `st ${st}`;
      chip.textContent = st.replace('_', ' ');
      item.appendChild(chip);
    }
    item.addEventListener('mouseenter', () => {
      if (searchState.active === i) return;
      searchState.active = i;
      paintSearchActive();
    });
    item.addEventListener('click', () => selectSearchResult(i));
    $searchList.appendChild(item);
  });
}

function paintSearchActive() {
  const rows = $searchList.querySelectorAll('.sb-item');
  rows.forEach((row, i) => row.classList.toggle(
    'active', i === searchState.active));
  // Keyboard navigation must keep the highlighted row visible inside the
  // 5-row-tall scroll viewport (the full match list is reachable by scroll).
  const cur = rows[searchState.active];
  if (cur && typeof cur.scrollIntoView === 'function') {
    cur.scrollIntoView({ block: 'nearest' });
  }
}

function moveSearchSelection(delta) {
  if (!searchState.results.length) return;
  const n = searchState.results.length;
  searchState.active = (searchState.active + delta + n) % n;
  paintSearchActive();
}

function selectSearchResult(idx) {
  const rec = searchState.results[idx];
  if (!rec || rec.id == null) return;
  const d = rec.data || {};
  const nodeId = String(rec.id);
  closeSearchOverlay();
  focusNodeWithCamera(nodeId);
  showToast(`focused <b>${escapeHtml(d.title || d.label || nodeId)}</b>`);
}

function openSearchOverlay() {
  if (searchState.open) {
    $searchInput.focus();
    $searchInput.select();
    return;
  }
  hidePopup();
  closeAllPopovers();
  searchState.open = true;
  searchState.results = [];
  searchState.active = 0;
  $searchInput.value = '';
  $searchList.innerHTML = '';
  $searchOverlay.classList.add('show');
  $searchInput.focus();
}

function closeSearchOverlay() {
  if (!searchState.open) return;
  searchState.open = false;
  searchState.results = [];
  searchState.active = -1;
  $searchOverlay.classList.remove('show');
  if (document.activeElement === $searchInput) $searchInput.blur();
}

$searchInput.addEventListener('input', () => {
  searchState.active = 0;
  renderSearchResults();
});

$searchInput.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    e.preventDefault();
    e.stopPropagation();
    closeSearchOverlay();
  } else if (e.key === 'ArrowDown') {
    e.preventDefault();
    e.stopPropagation();
    moveSearchSelection(1);
  } else if (e.key === 'ArrowUp') {
    e.preventDefault();
    e.stopPropagation();
    moveSearchSelection(-1);
  } else if (e.key === 'Enter' || e.key === 'Return') {
    e.preventDefault();
    e.stopPropagation();
    if (searchState.results.length) {
      selectSearchResult(searchState.active >= 0 ? searchState.active : 0);
    }
  }
});

// Clicking the dimmed backdrop / anything outside the glass bar closes it.
$searchOverlay.addEventListener('mousedown', (e) => {
  if (!$searchBar.contains(e.target)) closeSearchOverlay();
});

// Canvas hotkeys — S toggles selection mode (fold/unfold the tool), A selects
// every available node, C clears the selection, D sends the selection to the
// download queue, E expands the selection, F focuses the camera on all nodes.
// Never while typing in an input, while the Settings modal is open (its own
// inputs must never trigger canvas hotkeys), or while the expand/delete
// warnings are up (the Esc/Enter handler at the top of the file owns that
// keyboard).
// Keys with nothing to act on do nothing (A with no selectable nodes, C/D/E
// with an empty selection), and E is a no-op while a bulk expansion is running.
document.addEventListener('keydown', (e) => {
  if (settingsOpen()) return;
  if (fbOpen()) return;           // folder browser owns the keyboard
  // ctrl+f (cmd+f on macOS) opens the graph search overlay from anywhere —
  // even while another input has focus, like the browser's own find. When it
  // is already open this just re-focuses/selects the query field.
  if ((e.ctrlKey || e.metaKey) && (e.key === 'f' || e.key === 'F')) {
    if (e.preventDefault) e.preventDefault();
    openSearchOverlay();
    return;
  }
  if (searchOverlayOpen()) return;  // the search overlay owns the keyboard
  if (editingActiveElement()) return;
  if (expandWarnOpen()) return;   // handled by the modal's Esc/Enter handler
  if (deleteWarnOpen()) return;   // handled by the modal's Esc/Enter handler
  if (e.key === 's' || e.key === 'S') {
    if (e.preventDefault) e.preventDefault();
    toggleSelectionMode();
  } else if (e.key === 'a' || e.key === 'A') {
    if (e.preventDefault) e.preventDefault();
    selectAllAvailable();
  } else if (e.key === 'c' || e.key === 'C') {
    if (e.preventDefault) e.preventDefault();
    clearMultiSelection();
  } else if (e.key === 'd' || e.key === 'D') {
    if (e.preventDefault) e.preventDefault();
    addSelectionToQueue();
  } else if (e.key === 'e' || e.key === 'E') {
    if (e.preventDefault) e.preventDefault();
    expandSelectionNodes();      // no-op while expandingAll is in flight
  } else if (e.key === 'f' || e.key === 'F') {
    if (e.preventDefault) e.preventDefault();
    // With a left-click focus selection active, F focuses the camera on THAT
    // node only (the same smooth focus drift as a search result). Without one,
    // F keeps its original job: fit/recenter the camera on ALL nodes.
    if (state.selected && nodeDatum(state.selected)) {
      focusNodeWithCamera(state.selected);
    } else {
      focusAllNodes();
    }
  }
});

/* ------------------------------------------------------------------------ */
/* download queue panel (right dock): spinner, counters, controls, list      */
/* ------------------------------------------------------------------------ */
const $queuePanel = document.getElementById('queue-panel');
const $qpArrow = document.getElementById('qp-arrow');
const $qpList = document.getElementById('qp-list');

// The queue records deliberately have NO visible scroll slider (see the
// `#queue-panel .qp-list` CSS). Because such an element is not always a
// compositor scroll target, the wheel is handled explicitly: it scrolls the
// list by the wheel delta and swallows the native scroll so the two can never
// double-apply. Touch scrolling keeps working natively.
$qpList.addEventListener('wheel', (e) => {
  const max = $qpList.scrollHeight - $qpList.clientHeight;
  if (max <= 0) return;
  // deltaMode 1 = lines (some mice/browsers); convert to approximate pixels.
  const step = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY;
  if (!step) return;
  const next = Math.max(0, Math.min(max, $qpList.scrollTop + step));
  e.preventDefault();
  $qpList.scrollTop = next;
}, { passive: false });

const QP_POLL_ACTIVE_MS = 2000;   // while anything is pending/downloading
const QP_POLL_IDLE_MS = 8000;     // quiet re-check (CLI-added batches, etc.)

const QP_STATUS_LABEL = {
  pending: 'queued',
  downloading: 'downloading',
  completed: 'done',
  failed: 'failed',
  cancelled: 'cancelled',
  paused: 'paused',
};

function qpToggle() {
  state.queue.expanded = !state.queue.expanded;
  $queuePanel.classList.toggle('expanded', state.queue.expanded);
  $qpArrow.textContent = state.queue.expanded ? '▲' : '▼';
  if (state.queue.expanded) refreshQueue();
}

// Fetch the queue status + the scheduler state and re-render everything
// (spinner, counters, list, graph sync), then schedule the next poll.
async function refreshQueue() {
  try {
    const [st, sched] = await Promise.all([
      fetchJSON('/api/downloads/queue'),
      // The gate state is metadata: if it's down, the panel still works.
      fetchJSON('/api/scheduler').catch(() => null),
    ]);
    state.queue.lastStatus = st;
    state.queue.lastScheduler = sched;
    state.queue.lastCompleted = st.last_completed;
    // Only ACTIVE queue rows lock a track out of selection. Terminal rows
    // (completed/failed/cancelled) don't: completed is already locked by the
    // downloaded rule, cancelled/failed tracks must be selectable again.
    const active = ['pending', 'downloading'];
    state.queueIds = new Set((st.items || [])
      .filter((i) => active.includes(i.status)).map((i) => i.track_id));
    updateSelectionBar();   // +N bubbles depend on what is already queued
    qpRender(st);
    qpRenderSchedulerHint(sched, st);
    syncGraphFromQueue(st.items || []);
    applyQueueFlags();
  } catch { /* backend down — the panel just goes quiet */ }
  qpScheduleNext(state.queue.lastStatus);
}

/* A small non-intrusive line under the queue header explaining WHY nothing
 * seems to be moving: the single execution slot is busy with a higher-priority
 * task (an expand, a direct download, an artwork fetch). Purely informational
 * — no error, no state reset; the queue resumes automatically. */
function qpRenderSchedulerHint(sched, st) {
  const host = document.getElementById('qp-sched-hint');
  if (!host) return;
  const counts = (st && st.counts) || {};
  const queuedLeft = (counts.pending || 0) > 0;
  if (sched && sched.active
      && !/download queue|queue download/i.test(sched.active.label || '')
      && queuedLeft) {
    const who = sched.active.label || 'another task';
    host.textContent = `waiting while “${who}” finishes…`;
    host.style.display = '';
  } else {
    host.style.display = 'none';
  }
}

function qpScheduleNext(st) {
  clearTimeout(state.queue.timer);
  const active = (st && ((st.counts.pending || 0) + (st.counts.downloading || 0))) || 0;
  state.queue.timer = setTimeout(refreshQueue,
    active > 0 ? QP_POLL_ACTIVE_MS : QP_POLL_IDLE_MS);
}

function qpRender(st) {
  const downloading = (st.counts.downloading || 0) > 0;
  $queuePanel.classList.toggle('downloading', downloading);

  // Folded-state counters: three bold colored numbers, no text —
  // downloaded (green) · queued (grey) · failed (red).
  const queued = (st.counts.pending || 0) + (st.counts.downloading || 0);
  document.getElementById('qpc-ok').textContent = st.counts.completed || 0;
  document.getElementById('qpc-queued').textContent = queued;
  document.getElementById('qpc-fail').textContent = st.counts.failed || 0;

  // Download destination for the current batch ('' -> downloads wait).
  state.queue.lastDestination = st.output_dir || '';

  // Single Pause ⏸ / Resume ▶ toggle — label + accent flip with worker state.
  const paused = st.worker && st.worker.paused;
  const toggleBtn = document.getElementById('qp-toggle');
  toggleBtn.textContent = paused ? 'Resume ▶' : 'Pause ⏸';
  toggleBtn.classList.toggle('resume', !!paused);

  // Cancel All while anything is active; Clear All once nothing is left to
  // cancel (all rows are terminal / the queue is idle).
  const hasActive = queued > 0;
  const cancelBtn = document.getElementById('qp-cancel');
  cancelBtn.textContent = hasActive ? 'Cancel All' : 'Clear All';
  cancelBtn.title = hasActive
    ? 'Cancel every pending download and clean partial files'
    : 'Delete every finished row (completed/failed/cancelled)';

  // Open-in-finder: enabled only when at least one track has completed.
  document.getElementById('qp-finder').disabled = !st.last_completed;

  // Retry Failed (↻): enabled only while at least one row has failed — it
  // re-queues exactly the red failed rows for another attempt.
  document.getElementById('qp-retry').disabled = (st.counts.failed || 0) === 0;

  // Filter + rows.
  const items = st.items || [];
  const filter = state.queue.filter;
  const visible = items.filter((it) => {
    if (filter === 'completed') return it.status === 'completed';
    if (filter === 'queued') return it.status === 'pending'
      || it.status === 'downloading';
    if (filter === 'failed') return it.status === 'failed';
    return true;
  });

  $qpList.innerHTML = '';
  if (!items.length) {
    $qpList.innerHTML =
      '<div class="qp-empty">Queue is empty — select tracks, then “Add to Queue”</div>';
    return;
  }
  if (!visible.length) {
    $qpList.innerHTML =
      '<div class="qp-empty">nothing here under this filter</div>';
    return;
  }
  for (const it of visible) $qpList.appendChild(qpRow(it));
}

function qpRow(it) {
  const row = document.createElement('div');
  row.className = 'qp-item';
  row.title = it.title
    ? (it.artist ? `${it.artist} - ${it.title}` : it.title)
    : it.track_id;

  const name = it.title ? (it.artist
    ? `${it.artist} · ${it.title}` : it.title) : it.track_id;
  const body = document.createElement('div');
  body.className = 't';
  const titleEl = document.createElement('div');
  titleEl.className = 'title';
  titleEl.textContent = name;
  body.appendChild(titleEl);
  if (it.error_message) {
    const errEl = document.createElement('div');
    errEl.className = 'artist';
    errEl.textContent = it.error_message;
    body.appendChild(errEl);
  }
  row.appendChild(body);

  const stat = document.createElement('span');
  stat.className = `stat ${it.status}`;
  stat.textContent = QP_STATUS_LABEL[it.status] || it.status;
  row.appendChild(stat);

  const rm = document.createElement('button');
  rm.className = 'rm';
  rm.textContent = '×';
  rm.title = 'Remove from queue';
  row.appendChild(rm);

  // Spec: clicking a row (or its ×) removes that track from the queue.
  row.addEventListener('click', (e) => {
    if (e.target.closest('.rm')) return;   // the × button handles it below
    qpRemove(it.track_id);
  });
  rm.addEventListener('click', () => qpRemove(it.track_id));
  return row;
}

async function qpRemove(trackId) {
  try {
    const res = await fetchJSON(
      `/api/downloads/queue/${encodeURIComponent(trackId)}`,
      { method: 'DELETE' });
    showToast(res.removed
      ? `removed <b>${escapeHtml(trackId)}</b> from the download queue`
      : 'remove failed');
  } catch (err) {
    showToast(`remove failed: ${escapeHtml(err.message)}`);
  }
  refreshQueue();
}

// Keep the current graph's node statuses in lock-step with queue progress:
// a track that finished downloading flips its node to the green 'downloaded'
// state without needing a full graph reload.
function syncGraphFromQueue(items) {
  for (const it of items || []) {
    if (it.status !== 'completed') continue;
    const datum = graph.getElementData(it.track_id);
    if (datum && datum.data && !datum.data.downloaded) {
      updateNodeData(it.track_id, { downloaded: true, state: 'downloaded' });
    }
  }
}

document.getElementById('qp-head').addEventListener('click', qpToggle);

document.getElementById('qp-toggle').addEventListener('click', async () => {
  const paused = state.queue.lastStatus
    && state.queue.lastStatus.worker && state.queue.lastStatus.worker.paused;
  try {
    if (paused) {
      await fetchJSON('/api/downloads/resume', { method: 'POST' });
      showToast('queue resumed');
    } else {
      await fetchJSON('/api/downloads/pause', { method: 'POST' });
      showToast('queue paused — the current download finishes');
    }
  } catch (err) { showToast(`failed: ${escapeHtml(err.message)}`); }
  refreshQueue();
});

// Cancel All while anything is still queued; Clear All once nothing is left.
document.getElementById('qp-cancel').addEventListener('click', async () => {
  const st = state.queue.lastStatus || {};
  const queued = ((st.counts && st.counts.pending) || 0)
    + ((st.counts && st.counts.downloading) || 0);
  try {
    if (queued > 0) {
      const res = await fetchJSON('/api/downloads/cancel', { method: 'POST' });
      showToast(`cancelled <b>${res.cancelled || 0}</b> pending download(s)` +
                (res.cleaned ? ` · ${res.cleaned} partial file(s) cleaned` : ''));
    } else {
      const res = await fetchJSON('/api/downloads/clear', { method: 'POST' });
      showToast(`cleared <b>${res.cleared || 0}</b> finished row(s) from the queue`);
    }
  } catch (err) { showToast(`failed: ${escapeHtml(err.message)}`); }
  refreshQueue();
});

// Retry every failed download (↻): flips the red failed rows back to pending
// for a fresh attempt — completed/cancelled rows are left untouched, so the
// panel's history stays visible.
document.getElementById('qp-retry').addEventListener('click', async () => {
  try {
    const res = await fetchJSON('/api/downloads/retry', { method: 'POST' });
    showToast(`retrying <b>${res.retried || 0}</b> failed download(s)`);
  } catch (err) { showToast(`retry failed: ${escapeHtml(err.message)}`); }
  refreshQueue();
});

// Open the most recently downloaded track's folder in the OS file manager.
document.getElementById('qp-finder').addEventListener('click', async () => {
  const trackId = state.queue.lastCompleted;
  if (!trackId) { showToast('nothing downloaded yet'); return; }
  try {
    const res = await fetchJSON(
      `/api/tracks/${encodeURIComponent(trackId)}/reveal`, { method: 'POST' });
    showToast(res.ok
      ? `revealing <b>${escapeHtml(res.path ? res.path.split('/').pop() : trackId)}</b> in finder`
      : 'reveal failed');
  } catch (err) { showToast(`reveal failed: ${escapeHtml(err.message)}`); }
});

/* --- download destination (📁↓): the current batch's save folder --------- */
const $qpDest = document.getElementById('qp-dest');
const $qpDestInput = document.getElementById('qp-dest-input');

// The 📁↓ button toggles the destination row and pre-fills the current value
// (which is the config default until the user picks a specific folder). The
// input itself IS the path display — no separate current-path text.
document.getElementById('qp-dest-btn').addEventListener('click', () => {
  const show = $qpDest.style.display === 'none';
  $qpDest.style.display = show ? '' : 'none';
  if (show) {
    $qpDestInput.value = state.queue.lastDestination || '';
    $qpDestInput.focus();
  }
});

// The destination auto-applies as it is entered (no Set button): typing saves
// after a short debounce, Enter flushes immediately, blur catches any leftover
// edit. The row stays open so the current path stays visible — including the
// one chosen through the 📁 folder browser.
let qpDestTimer = null;
async function qpApplyDestination() {
  const folder = $qpDestInput.value.trim();
  try {
    await postJSON('/api/downloads/destination', { folder });
    showToast(folder
      ? `download destination: <b>${escapeHtml(folder)}</b>`
      : 'download destination cleared');
  } catch (err) {
    showToast(`set destination failed: ${escapeHtml(err.message)}`);
  }
  await refreshQueue();          // panel's lastDestination stays in sync
}
function qpDestAutoSave() {
  clearTimeout(qpDestTimer);
  qpDestTimer = setTimeout(qpApplyDestination, 400);
}
$qpDestInput.addEventListener('input', qpDestAutoSave);
$qpDestInput.addEventListener('blur', () => {
  clearTimeout(qpDestTimer);
  qpApplyDestination();
});
$qpDestInput.addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    e.preventDefault();
    clearTimeout(qpDestTimer);
    qpApplyDestination();
  }
});
document.getElementById('qp-dest-browse').addEventListener('click', () => {
  openFolderBrowser({
    initial: $qpDestInput.value.trim(),
    onSelect: (p) => {
      // Put the chosen path into the input (exactly as if it were typed) and
      // apply it — the row stays open, so the path remains visible.
      $qpDestInput.value = p;
      clearTimeout(qpDestTimer);
      qpApplyDestination();
    },
  });
});

for (const btn of document.querySelectorAll('.qp-filter')) {
  btn.addEventListener('click', () => {
    state.queue.filter = btn.dataset.filter;
    for (const b of document.querySelectorAll('.qp-filter')) {
      b.classList.toggle('active', b === btn);
    }
    if (state.queue.lastStatus) qpRender(state.queue.lastStatus);
  });
}

// Built-in node hover. The expand button is given pointerEvents:'auto' at all
// times (see drawExpandShape) so it stays part of the node's hoverable region;
// that makes hovering the button keep the node hovered, and leaving the node
// (card + button) hides it — no manual hit-testing required.
graph.on('node:pointerenter', (evt) => nodeHover(evt.target?.id, true, evt));
graph.on('node:pointerleave', (evt) => nodeHover(evt.target?.id, false, evt));

// This G6 build never emits `node:click`/`canvas:click` on a click — only the
// raw `node:pointerdown` / `node:pointerup` events. So a "click" is synthesized
// here from a press+release on the same node with little travel (a drag/pan
// doesn't qualify).
// `evt.target` may be a sub-shape (artwork, accent, label) without its own id,
// so climb the shape ancestors to find the owning graph node.
function resolveNodeId(evt) {
  for (const start of [evt.target, evt.originalTarget]) {
    let el = start;
    for (let i = 0; el && i < 8; i++, el = el.parentElement) {
      if (el && el.id && graph.getElementData(el.id)) return el.id;
    }
  }
  return '';
}

let nodePress = null;   // { id, x, y } pointerdown that may become a click
graph.on('node:pointerdown', (evt) => {
  const [px, py] = eventPoint(evt.client);
  nodePress = { id: evt.target?.id, x: px, y: py };
});

graph.on('node:pointerup', (evt) => {
  const nodeId = evt.target?.id ||
    resolveNodeId(evt);   // fall back to climbing sub-shape ancestors
  const datum = nodeId && graph.getElementData(nodeId);
  if (!datum || !datum.data) { nodePress = null; return; }
  const [px, py] = eventPoint(evt.client);
  // A click = press + release on the same node with little travel (a drag/pan
  // doesn't qualify). If the gesture panned the canvas (started on a link or
  // ran off the node into empty canvas), do not treat it as a node click.
  const ok = nodePress && nodePress.id === nodeId && !canvasDragging &&
    Math.hypot(px - nodePress.x, py - nodePress.y) <= 6;
  nodePress = null;
  if (!ok) return;
  // Note: graph-level node events are re-emitted proxies and don't carry
  // preventDefault (a bare call throws and kills the whole handler).
  if (evt && evt.preventDefault) evt.preventDefault();
  const d = datum.data;
  const intent = subShapeIntent(evt);

  if (intent.startsWith('expandbtn')) {
    // G6 hit-tests every node's expand badge (pointerEvents stays 'auto' so
    // aiming/hover works), so the event's node may not be the one under the
    // cursor when badges overlap. The node the user is actually aiming at is
    // the HOVERED one (its badge is the visible button), so expand that.
    return expandNode(state.hovered || d.trackId);
  }
  // Multi-select mode: clicking toggles membership instead of touching the
  // focus selection / opening the widget. EVERY node can be selected (even
  // downloaded/blacklisted/in-queue — the queue action later filters what is
  // actually queueable); expanding works on all of them too.
  if (state.selectionMode) {
    toggleMultiSelect(nodeId, d);
    return;
  }
  // Plain left click (the selection tool is NOT active):
  //  - first click on a node = focus selection only (the node + its linked
  //    neighbours light up, links turn blue/dashed, everything else dims);
  //    NO widget yet;
  //  - second click on the SAME selected node opens the widget (a further
  //    click closes the widget again — closing never clears the selection).
  if (state.selected === nodeId) {
    if (popupTrackId === d.trackId && $popup.classList.contains('show')) {
      hidePopup();                 // close the widget, keep the selection
    } else {
      showPopup(d, [px, py]);      // 2nd click opens it
    }
    return;
  }
  hidePopup();                     // switching focus hides any old widget
  setSelected(nodeId);             // only the selection appears — no widget
});

// canvas:click also doesn't fire in this build. A left-drag that pans the
// canvas must PRESERVE the focus selection (G6 emits canvas:pointerup even at
// the end of a pan); only a genuine click (no pan) on empty canvas clears the
// focus selection (and closes the widget) + UI popovers.
let canvasDragging = false;
// Reset on EVERY pointerdown (not just canvas:pointerdown): a drag that starts
// on a link line targets the canvas, but the NEXT press may land on a node —
// a stale `true` would otherwise make that node click look like a pan.
graph.on('pointerdown', () => { canvasDragging = false; });
graph.on('canvas:pointerup', () => {
  panGesture = null;
  setCanvasCursor('default');
  if (canvasDragging) return;      // pan end — keep the selection
  clearFocusSelection();
  closeAllPopovers();
  state.expandFor = null;
});

/* ------------------------------------------------------------------------ */
/* canvas panning (replaces G6's drag-canvas behavior)                       */
/* G6's built-in drag gesture can wedge after a graph edit removes a node:   */
/* its synthetic `canvas:drag*` stream stops firing, so the canvas can no    */
/* longer be moved. Panning is therefore driven by the reliable canvas       */
/* pointer events — a press on empty canvas/edge starts a gesture, window    */
/* pointermove translates the viewport, and release ends it. Node presses    */
/* are `node:pointerdown` and deliberately never start a pan.                */
/* ------------------------------------------------------------------------ */
// Movement (px) before a press counts as a pan rather than a click.
const PAN_START_THRESHOLD = 2;
let panGesture = null;   // { pointerId, x, y, moved }

/* The G6 canvas owns its own cursor (the built-in drag-canvas behavior used to
 * swap it for 'grabbing' during a pan). Keep that affordance for our own pan:
 * ask G6 to set the canvas cursor AND stamp a body class whose CSS rule wins
 * over any cursor G6's event service re-applies mid-gesture. */
function setCanvasCursor(cursor) {
  try { graph.getCanvas().setCursor(cursor); } catch { /* cosmetic only */ }
  try {
    document.body.classList.toggle('is-canvas-grabbing', cursor === 'grabbing');
  } catch { /* cosmetic only */ }
}

graph.on('canvas:pointerdown', (evt) => {
  // Left button only (pointer events may omit `button` for touch/pen).
  if (evt && evt.button != null && evt.button !== 0) return;
  const [x, y] = eventPoint(evt && (evt.client || evt.viewport));
  panGesture = { pointerId: evt ? evt.pointerId : undefined,
                 x, y, moved: false };
});

window.addEventListener('pointermove', (e) => {
  if (!panGesture) return;
  if (panGesture.pointerId != null && e.pointerId !== panGesture.pointerId) {
    return;
  }
  const dx = e.clientX - panGesture.x;
  const dy = e.clientY - panGesture.y;
  if (!panGesture.moved
      && Math.hypot(dx, dy) <= PAN_START_THRESHOLD) {
    return;                        // still a click, not a pan (yet)
  }
  panGesture.moved = true;
  panGesture.x = e.clientX;
  panGesture.y = e.clientY;
  canvasDragging = true;
  setCanvasCursor('grabbing');
  markPanningActive();
  try { graph.translateBy([dx, dy], false); } catch { /* keep going */ }
}, { passive: true });

const endCanvasPan = (e) => {
  if (!panGesture) return;
  if (e && panGesture.pointerId != null && e.pointerId !== panGesture.pointerId) {
    return;
  }
  if (panGesture.moved) setCanvasCursor('default');
  panGesture = null;
};
window.addEventListener('pointerup', endCanvasPan);
window.addEventListener('pointercancel', endCanvasPan);

/* ------------------------------------------------------------------------ */
/* expansion (per-node hover button + bulk "expand selection")               */
/* ------------------------------------------------------------------------ */
async function expandNode(trackId, count) {
  if (!trackId) return;
  if (state.expanding.has(trackId)) return;      // no duplicate requests
  // The Node Expansion setting drives how many children are generated.
  count = count || expandCount();
  state.expanding.add(trackId);
  hidePopup();

  // button spinner state on the node itself — stays visible for the WHOLE
  // request, including the time spent waiting in the backend scheduler queue
  // (e.g. while an active download finishes; the gate is non-preemptive).
  updateNodeData(trackId, { expandState: 'loading' });
  setStatus(`expanding “${trackId}”… (throttled YouTube pull)`);

  try {
    const payload = await postJSONWithBudget('/api/graph/expand',
                                             { track_id: trackId, count,
                                               session: state.current });
    // Toast the NET NEW nodes, not the graph's total: the backend returns the
    // whole updated graph, so count the difference between what's in the
    // canvas now and the new payload (payload.stats.nodes is the TOTAL).
    const before = graph.getData().nodes.length;
    const added = Math.max(0, (payload.nodes || []).length - before);
    // Update the graph but keep the camera: a full render() would re-run
    // `autoFit: view`, zooming/re-centering to fit the newly grown graph.
    applyGraphData(payload, { fit: false });     // full updated graph, session-scoped
    showToast(`expanded <b>${escapeHtml(trackId)}</b> · ` +
              `+${added} new ${added === 1 ? 'track' : 'tracks'}`);
    setStatus('');
  } catch (err) {
    // 503 = the scheduler wait budget elapsed server-side (gate busy far
    // longer than one track download); phrase it as a retryable busy state.
    const busy = String(err.message || '').startsWith('503');
    setStatus(busy ? `expand queued behind a long download — try again`
                   : `expand failed: ${err.message}`);
    updateNodeData(trackId, { expandState: 'idle' });
  } finally {
    state.expanding.delete(trackId);
    state.expandFor = null;
    cancelExpandHide();
    // Make the post-expansion "Expand →" button disappear. Clearing expandFor
    // alone doesn't repaint the already-rendered badge, so fade it out — unless
    // the user is still hovering this node (then hover keeps it visible).
    if (state.hovered !== trackId) {
      const el = graph.context?.element?.elementMap?.[trackId];
      const badge = el && el.shapeMap && el.shapeMap['expandbtn'];
      const cur = badge && badge.style ? badge.style.opacity : 0;
      if (cur > 0.5) fadeBtn(trackId, 1, 0);
    }
  }
}

document.getElementById('btn-refresh').addEventListener('click', () => {
  if (state.current) loadGraph(state.current);
});

/* ------------------------------------------------------------------------ */
/* settings modal (⚙): edit + persist runtime settings, library scan paths, */
/* multi-path resync, and the destructive-but-non-destructive Clear All      */
/* App Data. Everything auto-saves with a subtle status indicator.           */
/* ------------------------------------------------------------------------ */
let settingsDirty = new Map();  // key -> pending value (debounced save)
let settingsSaveTimer = null;
let settingsSaving = false;
let libPaths = { default: '', custom: [] };
let libDrafts = [];             // unsaved "add path" draft ROW elements

const $settingsModal = document.getElementById('settings-modal');
const $settingsSections = document.getElementById('sm-sections');
const $settingsSaveState = document.getElementById('sm-save-state');

function settingsOpen() {
  return $settingsModal.classList.contains('show');
}

/* How many children a node expansion creates — the Node Expansion setting. */
function expandCount() {
  const v = settingsData && settingsData.current
    ? settingsData.current.branching_count : null;
  return (typeof v === 'number' && v >= 1 && v <= 50) ? v : 8;
}

/* Whether the bulk-expand confirmation is enabled (default: on). */
function expandWarningEnabled() {
  const v = settingsData && settingsData.current
    ? settingsData.current.expand_warning_enabled : null;
  return typeof v === 'boolean' ? v : true;
}

/* How many selected nodes trigger the bulk-expand confirmation (default: 100). */
function expandWarningThreshold() {
  const v = settingsData && settingsData.current
    ? settingsData.current.expand_warning_threshold : null;
  return (typeof v === 'number' && v >= 1) ? v : 100;
}

async function loadSettings() {
  settingsData = await fetchJSON('/api/settings');
  // LOD thresholds + medium text size live in settings: re-render at the
  // current zoom so any change shows immediately.
  try { reapplyLodTier(); } catch { /* graph not ready yet */ }
  return settingsData;
}

/* Is a pending edit ready to be sent? A numeric box that the user has cleared
 * (mid-edit, about to retype) is intentionally NOT ready — see the pure
 * settingEditReady() in app.helpers.js for the rule. Empty numeric edits stay
 * pending until the field is committed (blur / Enter / any modal close). */
function settingValueReady(key, raw) {
  const spec = settingsData && settingsData.schema
    ? settingsData.schema[key] : null;
  return settingEditReady(spec, raw);
}

function storedSettingValue(key) {
  return settingsData && settingsData.current
    ? settingsData.current[key] : undefined;
}

/* The live value of one setting: a pending unsaved edit when present,
 * otherwise the last saved value. Used by the delay tip so it reflects what
 * the user is typing before the save lands. */
function currentSettingValue(key) {
  if (settingsDirty.has(key)) {
    const v = settingsDirty.get(key);
    if (settingValueReady(key, v)) return v;
  }
  return storedSettingValue(key);
}

async function loadLibPaths() {
  try {
    libPaths = await fetchJSON('/api/library/paths');
  } catch { libPaths = { default: '', custom: [] }; }
  return libPaths;
}

function setSaveState(text, kind) {
  $settingsSaveState.textContent = text || '';
  $settingsSaveState.className = kind || '';
}

function queueSettingsSave() {
  clearTimeout(settingsSaveTimer);
  settingsSaveTimer = null;
  // While the only pending edits are cleared numeric boxes, there is nothing
  // to save yet — just show that editing is in progress and wait for the
  // commit (blur / Enter / close).
  for (const [k, v] of settingsDirty) {
    if (settingValueReady(k, v)) {
      setSaveState('Saving…', 'saving');
      settingsSaveTimer = setTimeout(flushSettingsSaves, 500);
      return;
    }
  }
  setSaveState('editing…', 'saving');
}

/* POST every pending setting; merge the applied values; revert any control
 * whose value the backend rejected (so no input lies about its state). */
async function flushSettingsSaves() {
  clearTimeout(settingsSaveTimer);
  settingsSaveTimer = null;
  if (!settingsDirty.size) return;
  if (settingsSaving) {
    // A save is already in flight — retry shortly so the pending values are
    // never silently dropped (their timer was just cleared).
    settingsSaveTimer = setTimeout(flushSettingsSaves, 250);
    return;
  }
  const values = {};
  const held = new Map();       // cleared numeric boxes: not saveable yet
  for (const [k, v] of settingsDirty) {
    if (!settingValueReady(k, v)) { held.set(k, v); continue; }
    // Drop edits that already match the saved value (e.g. a commit racing the
    // debounced save of the same edit) so no redundant request goes out.
    const stored = storedSettingValue(k);
    if (stored != null && String(v) === String(stored)) continue;
    values[k] = v;
  }
  settingsDirty.clear();
  for (const [k, v] of held) settingsDirty.set(k, v);
  if (!Object.keys(values).length) {
    // Nothing saveable: keep the current indicator (e.g. a 'Saved' from the
    // debounced save of this same edit) unless an empty box is still pending.
    if (held.size) setSaveState('editing…', 'saving');
    return;
  }
  settingsSaving = true;
  setSaveState('Saving…', 'saving');
  try {
    const res = await postJSON('/api/settings', { values });
    for (const k of (res.updated || [])) {
      if (settingsData && settingsData.current) settingsData.current[k] = res.values[k];
    }
    if ((res.updated || []).some((k) => k === 'lod_full_detail_zoom'
        || k === 'lod_medium_detail_zoom'
        || k === 'lod_medium_text_size')) {
      try { reapplyLodTier(); } catch { /* graph not ready yet */ }
    }
    // output_dir drives the default library path row — keep it in sync.
    if (res.updated && res.updated.includes('output_dir') && settingsModalVisible()) {
      await loadLibPaths();
      renderLibPathsList();
    }
    const errs = res.errors || {};
    if (Object.keys(errs).length) {
      const first = Object.entries(errs)[0];
      setSaveState(`error: ${first[1]}`, 'error');
      for (const k of Object.keys(errs)) revertControl(k, settingsData.current[k]);
    } else {
      setSaveState('Saved', 'saved');
    }
  } catch (err) {
    setSaveState(`save failed: ${err.message}`, 'error');
    for (const k of Object.keys(values)) {
      if (settingsData && settingsData.current) revertControl(k, settingsData.current[k]);
    }
  } finally {
    settingsSaving = false;
  }
}

function settingsModalVisible() {
  return $settingsModal.classList.contains('show');
}

function revertControl(key, stored) {
  const input = document.querySelector(`[data-skey="${key}"]`);
  if (!input) return;
  input.classList.add('invalid');
  try { input.value = stored == null ? '' : String(stored); } catch { /* textarea-ish */ }
}

/* Commit ONE settings field. Called from blur / Enter and from any modal
 * interaction that takes focus away. A cleared numeric box is silently put
 * back to its last saved value (an empty number is not a value); anything
 * else is handed straight to the save queue. */
function commitSettingInput(key, input) {
  const el = input || document.querySelector(`[data-skey="${key}"]`);
  if (!el) return;
  if (!settingValueReady(key, el.value)) {
    settingsDirty.delete(key);
    el.classList.remove('invalid');
    const stored = storedSettingValue(key);
    el.value = stored == null ? '' : String(stored);
    if (!settingsDirty.size) setSaveState('', '');
    return;
  }
  // Nothing changed (e.g. the box was cleared and just restored, or the user
  // typed the same value back): never fire a redundant request.
  const stored = storedSettingValue(key);
  if (stored != null && String(el.value) === String(stored)) {
    settingsDirty.delete(key);
    el.classList.remove('invalid');
    return;
  }
  settingsDirty.set(key, el.value);
  flushSettingsSaves();
}

/* Restore every open field whose numeric box is empty (so the modal never
 * closes on a lie), then save whatever else is pending. */
function commitOpenSettingsInputs() {
  for (const el of document.querySelectorAll('[data-skey]')) {
    const key = el.dataset.skey;
    if (!key || el.type === 'checkbox') continue;
    if (settingValueReady(key, el.value)) continue;
    settingsDirty.delete(key);
    el.classList.remove('invalid');
    const stored = storedSettingValue(key);
    el.value = stored == null ? '' : String(stored);
  }
  flushSettingsSaves();
}

/* ------------------------------------------------------------------------ */
/* library section: default row + custom rows + ghost "+ add path" + resync */
/* ------------------------------------------------------------------------ */
function libRowEl(path, opts = {}) {
  const row = document.createElement('div');
  row.className = 'lib-row' + (opts.readOnly ? ' default' : '');
  row.dataset.liType = opts.readOnly ? 'default' : (opts.draft ? 'draft' : 'saved');
  row.__path = path || '';
  const input = document.createElement('input');
  input.className = 'lp-input';
  input.type = 'text';
  input.value = path || '';
  input.dataset.lp = row.dataset.liType;
  input.readOnly = !!opts.readOnly;
  row.appendChild(input);
  if (opts.readOnly) {
    const tag = document.createElement('span');
    tag.className = 'lp-tag';
    tag.textContent = 'default';
    tag.title = 'The configured output/library folder — always scanned, cannot be removed';
    row.appendChild(tag);
    // The default path is read-only (driven by the output_dir setting), but it
    // still gets a 📁 so the user can change it via the folder browser.
    const browse = document.createElement('button');
    browse.className = 'lp-browse';
    browse.textContent = '📁';
    browse.title = 'Change the default output/library folder';
    browse.addEventListener('click', () => {
      const input = row.querySelector('.lp-input');
      openFolderBrowser({
        initial: (input.value || '').trim(),
        onSelect: (p) => {
          settingsDirty.set('output_dir', p);
          queueSettingsSave();   // flush re-loads lib paths -> default row updates
        },
      });
    });
    row.appendChild(browse);
  } else {
    // non-empty on blur/Enter -> persist (add or replace); empty -> remove.
    input.addEventListener('blur', () => handleLibRowCommit(row));
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); handleLibRowCommit(row); }
    });
    const browse = document.createElement('button');
    browse.className = 'lp-browse';
    browse.textContent = '📁';
    browse.title = 'Browse for a folder';
    browse.addEventListener('click', (e) => {
      e.stopPropagation();
      openFolderBrowser({
        initial: (input.value || '').trim(),
        onSelect: (p) => {
          input.value = p;
          handleLibRowCommit(row);   // persist add/replace for this row
        },
      });
    });
    row.appendChild(browse);
    const rm = document.createElement('button');
    rm.className = 'lp-rm';
    rm.textContent = '×';
    rm.title = row.dataset.liType === 'draft'
      ? 'Discard this new row' : 'Remove this folder from the scan list';
    rm.addEventListener('click', () => removeLibRow(row));
    row.appendChild(rm);
  }
  return row;
}

function handleLibRowCommit(row) {
  const input = row.querySelector('.lp-input');
  const val = (input.value || '').trim();
  if (row.dataset.liType === 'default') return;          // read-only, no-op
  if (row.dataset.liType === 'draft') {
    const idx = libDrafts.indexOf(row);
    if (idx >= 0) libDrafts.splice(idx, 1);
    if (!val) { row.remove(); return; }                   // empty -> discard
    addLibPath(val);                                       // persist new
  } else if (!val) {
    removeLibPath(row.__path);                             // cleared -> remove
  } else if (val !== row.__path) {
    replaceLibPath(row.__path, val);                       // edited -> replace
  }
}

function removeLibRow(row) {
  if (row.dataset.liType === 'draft') {
    const idx = libDrafts.indexOf(row);
    if (idx >= 0) libDrafts.splice(idx, 1);
    row.remove();
    return;
  }
  removeLibPath(row.__path);
}

async function addLibPath(path) {
  try {
    await postJSON('/api/library/paths', { path });
    libDrafts = [];
    await loadLibPaths();
    renderLibPathsList();
    setSaveState('Saved', 'saved');
  } catch (err) {
    setSaveState(`add path failed: ${err.message}`, 'error');
  }
}

async function removeLibPath(path) {
  try {
    await fetchJSON('/api/library/paths?path=' + encodeURIComponent(path),
                    { method: 'DELETE' });
    await loadLibPaths();
    libDrafts = [];
    renderLibPathsList();
    setSaveState('removed from scan list', 'saved');
  } catch (err) {
    setSaveState(`remove failed: ${err.message}`, 'error');
  }
}

async function replaceLibPath(oldPath, newPath) {
  try {
    await postJSON('/api/library/paths', { path: newPath });
    await fetchJSON('/api/library/paths?path=' + encodeURIComponent(oldPath),
                    { method: 'DELETE' });
    await loadLibPaths();
    libDrafts = [];
    renderLibPathsList();
    setSaveState('Saved', 'saved');
  } catch (err) {
    setSaveState(`change failed: ${err.message}`, 'error');
  }
}

function renderLibPathsList() {
  const pathsEl = document.getElementById('lib-paths');
  pathsEl.innerHTML = '';
  pathsEl.appendChild(libRowEl(libPaths.default, { readOnly: true }));
  for (const p of libPaths.custom) pathsEl.appendChild(libRowEl(p, {}));
  for (const el of libDrafts) pathsEl.appendChild(el);
  const ghost = document.createElement('div');
  ghost.id = 'lib-ghost';
  ghost.innerHTML = '<span class="plus">＋</span><span>add custom library path</span>';
  ghost.addEventListener('click', () => {
    libDrafts.push(libRowEl('', { draft: true }));
    renderLibPathsList();
    const inputs = document.querySelectorAll('#lib-paths .lp-input');
    const last = inputs[inputs.length - 1];
    if (last && !last.readOnly) last.focus();
  });
  pathsEl.appendChild(ghost);
}

async function doResync(btn) {
  const result = document.getElementById('sm-resync-result');
  btn.disabled = true;
  result.className = '';
  result.textContent = 'Scanning local library folders…';
  try {
    const res = await fetchJSON('/api/library/resync', { method: 'POST' });
    result.textContent =
      `done · scanned ${res.scanned} file(s) · +${res.inserted} new · ` +
      `${res.updated} updated · ${res.skipped_no_id} without an id`;
    if (res.missing && res.missing.length) {
      result.classList.add('error');
      result.textContent += ' · missing folder(s): ' +
        res.missing.map((m) => m.split('/').pop()).join(', ');
    }
    if (state.current) await loadGraph(state.current);   // refresh counters
    refreshQueue();
  } catch (err) {
    result.classList.add('error');
    result.textContent = `resync failed: ${err.message}`;
  } finally {
    btn.disabled = false;
  }
}

/* ------------------------------------------------------------------------ */
/* settings section rendering (schema-driven) + data-management section      */
/* ------------------------------------------------------------------------ */
function renderRow(key, spec) {
  const row = document.createElement('div');
  row.className = 'sm-row';
  const k = document.createElement('div');
  k.className = 'k';
  k.innerHTML = `<span>${escapeHtml(spec.label || key)}</span>` +
    (spec.help ? `<small>${escapeHtml(spec.help)}</small>` : '');
  row.appendChild(k);
  const val = settingsData && settingsData.current
    ? settingsData.current[key] : (spec.control === 'toggle' ? false : '');
  if (spec.control === 'toggle') {
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.dataset.skey = key;
    cb.checked = !!val;
    cb.addEventListener('change', () => {
      settingsDirty.set(key, cb.checked);
      queueSettingsSave();
    });
    row.appendChild(cb);
  } else {
    const input = document.createElement('input');
    input.type = spec.control === 'number' ? 'number' : 'text';
    if (spec.control === 'number') {
      if (spec.min !== undefined) input.min = spec.min;
      if (spec.max !== undefined) input.max = spec.max;
      if (spec.step) input.step = spec.step;
    }
    input.value = val == null ? '' : String(val);
    input.dataset.skey = key;
    // Right-aligned text knobs (e.g. Download speed cap "1M") match the
    // number inputs' alignment and width (see the .align-right CSS rule).
    if (spec.align === 'right') input.classList.add('align-right');
    input.addEventListener('input', () => {
      input.classList.remove('invalid');
      settingsDirty.set(key, input.value);
      queueSettingsSave();
    });
    // Commit when the user leaves the box (Tab, clicking another box, clicking
    // anywhere else) or presses Enter. This is what saves a fully retyped
    // value and what quietly restores a cleared numeric box.
    input.addEventListener('blur', () => commitSettingInput(key, input));
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); commitSettingInput(key, input); }
    });
    row.appendChild(input);
    // Folder-valued settings (e.g. Output / library folder) get a 📁 picker.
    if (key === 'output_dir') {
      const browse = document.createElement('button');
      browse.className = 'sm-browse';
      browse.textContent = '📁';
      browse.title = 'Browse for a folder';
      browse.addEventListener('click', () => {
        openFolderBrowser({
          initial: (input.value || '').trim(),
          onSelect: (p) => {
            input.value = p;
            input.classList.remove('invalid');
            settingsDirty.set(key, p);
            queueSettingsSave();
          },
        });
      });
      row.appendChild(browse);
    }
    if (spec.control === 'number' && spec.unit) {
      const u = document.createElement('span');
      u.className = 'sm-unit';
      u.textContent = spec.unit;
      row.appendChild(u);
    }
  }
  return row;
}

/* Description line under the manual artist-recovery button: how many library
 * tracks still have no artist (registry-wide `missing_total`). */
function renderArtistNote(note, missing) {
  note.className = 'sec-help';
  note.innerHTML = missing > 0
    ? `<b>${missing}</b> track${missing === 1 ? '' : 's'} in your library `
      + 'have no artist yet — this recovers names a recommendation pull did '
      + 'not include, using the video credits / official channel.'
    : 'Every track in your library has an artist name. Recommendations that '
      + 'arrive without one are recovered automatically in the background.';
  return missing;
}

async function refreshArtistNote(note) {
  if (!note) return null;
  try {
    const cur = await fetchJSON('/api/tracks/artists?ids=');
    return renderArtistNote(note, Math.max(0, Number(cur.missing_total) || 0));
  } catch { return null; }   // backend busy — keep the current line
}

/* One manual artist-recovery pass from the Settings modal: queue a bigger
 * batch, then poll the registry-wide missing count until it settles. */
async function runArtistRecovery(btn, note) {
  const setNote = (html, isError) => {
    note.className = 'sec-help' + (isError ? ' error' : '');
    note.innerHTML = html;
  };
  const countText = (n) => `<b>${n}</b> track${n === 1 ? '' : 's'}`;
  btn.disabled = true;
  try {
    const res = await postJSON('/api/tracks/artists/enrich', { limit: 25 });
    if (!res.enabled) {
      setNote('Artist recovery is disabled (toggle above).');
      return;
    }
    let left = Math.max(0, Number(res.missing_total) || 0);
    setNote(`Queued <b>${res.queued}</b> lookup${res.queued === 1 ? '' : 's'} · `
      + `${countText(left)} still have no artist — this runs in the `
      + 'background, paced by the request delay.');
    // Poll the cheap read-only endpoint for the registry-wide count; the
    // graph nodes pick the recovered names up on their own schedule.
    for (let i = 0; i < 12; i++) {
      await new Promise((r) => setTimeout(r, 5000));
      let now = null;
      try {
        const cur = await fetchJSON('/api/tracks/artists?ids=');
        now = Math.max(0, Number(cur.missing_total) || 0);
      } catch { /* backend busy — keep the last number */ }
      if (now != null) {
        const recovered = Math.max(0, left - now);
        left = now;
        setNote(`${recovered ? `Recovered <b>${recovered}</b> · ` : ''}`
          + `${countText(left)} still have no artist.`);
        if (left === 0) break;
      }
    }
    scheduleArtistSync();          // patch whatever the graph is showing now
  } catch (err) {
    setNote(`Recovery failed: ${escapeHtml(err.message)}`, true);
  } finally {
    btn.disabled = false;
    refreshArtistNote(note);       // settle on the authoritative count
  }
}

function renderSettingsModal() {
  if (!$settingsSections) return;
  $settingsSections.innerHTML = '';
  const bySection = {};
  for (const [key, spec] of Object.entries((settingsData && settingsData.schema) || {})) {
    const sid = spec.section || 'downloads';
    (bySection[sid] = bySection[sid] || []).push([key, spec]);
  }
  for (const sec of (settingsData && settingsData.sections) || []) {
    const section = document.createElement('section');
    section.className = 'sm-section';
    const title = document.createElement('div');
    title.className = 'sec-title';
    title.textContent = `${sec.icon || ''} ${sec.title}`;
    section.appendChild(title);
    if (sec.help) {
      const h = document.createElement('div');
      h.className = 'sec-help';
      h.textContent = sec.help;
      section.appendChild(h);
    }
    if (sec.id === 'library') {
      const wrap = document.createElement('div');
      const pathsEl = document.createElement('div');
      pathsEl.id = 'lib-paths';
      wrap.appendChild(pathsEl);
      const resyncBtn = document.createElement('button');
      resyncBtn.id = 'sm-resync';
      resyncBtn.textContent = 'Resync / Rescan Library';
      resyncBtn.addEventListener('click', () => doResync(resyncBtn));
      wrap.appendChild(resyncBtn);
      const resResult = document.createElement('div');
      resResult.id = 'sm-resync-result';
      resResult.textContent = 'Also rescans the configured default library folder.';
      wrap.appendChild(resResult);
      section.appendChild(wrap);
      // The library path rows are rendered AFTER the section lands in the
      // document: renderLibPathsList() looks #lib-paths up by id, and the
      // section is only attached to the DOM below.
      section.__needsLibRender = true;
    } else if (sec.id === 'data') {
      const wrap = document.createElement('div');
      const h = document.createElement('div');
      h.className = 'sec-help';
      h.innerHTML = 'Wipes every track record, download-queue entry, session, canvas and ' +
        'graph from the database — <b>your local music files on disk are never touched</b>. ' +
        'Runtime settings and the scan folders are kept.';
      wrap.appendChild(h);
      const btn = document.createElement('button');
      btn.id = 'sm-clear';
      btn.textContent = 'Clear All App Data';
      btn.addEventListener('click', clearAppDataFlow);
      wrap.appendChild(btn);
      section.appendChild(wrap);
    } else {
      // Live tip for the whole download-delay pair: what the queue worker will
      // actually wait between two downloads right now (updates as you edit).
      // It is placed directly UNDER the jitter setting, i.e. right below the
      // two knobs it describes.
      let tip = null;
      let tipCur = null;
      let tipFor = null;
      let tipPlaced = false;
      if (sec.id === 'downloads') {
        tip = document.createElement('div');
        tip.id = 'sm-delay-tip';
        tip.className = 'sm-delay-tip';
        tipCur = () => ({
          delay_between_downloads_seconds:
            currentSettingValue('delay_between_downloads_seconds'),
          delay_between_downloads_jitter_seconds:
            currentSettingValue('delay_between_downloads_jitter_seconds'),
        });
        // app.helpers.js is cache-busted automatically by the server; stay
        // defensive anyway so a stale helper never kills the Settings modal.
        tipFor = (typeof downloadDelayTip === 'function')
          ? downloadDelayTip
          : () => 'Download delay: adjust the two settings above to change '
                  + 'the pause between tracks.';
        tip.textContent = tipFor(tipCur());
      }
      for (const [key, spec] of (bySection[sec.id] || [])) {
        section.appendChild(renderRow(key, spec));
        if (tip && key === 'delay_between_downloads_jitter_seconds') {
          section.appendChild(tip);        // tip follows its two settings
          tipPlaced = true;
        }
      }
      if (tip) {
        // Defensive: if the jitter row ever disappears from the schema the tip
        // still lands in the section instead of being silently dropped. (The
        // section is not in the document yet, so `isConnected` is false for
        // both cases — track placement explicitly.)
        if (!tipPlaced) section.appendChild(tip);
        const watch = new Set(['delay_between_downloads_seconds',
                               'delay_between_downloads_jitter_seconds']);
        section.addEventListener('input', (e) => {
          if (e.target && e.target.dataset && watch.has(e.target.dataset.skey)) {
            tip.textContent = tipFor(tipCur());
          }
        });
      }
      // Graph section: a manual "recover missing artists" action. The
      // automatic pass is bounded (see scheduleArtistSync); this lets the user
      // push through a bigger batch and watch the missing count drop.
      if (sec.id === 'graph') {
        const wrap = document.createElement('div');
        wrap.className = 'sm-artist-fix';
        const btn = document.createElement('button');
        btn.id = 'sm-artist-enrich';
        btn.textContent = 'Recover missing artists';
        btn.title = 'Look up the artist for tracks that have none '
          + '(one paced YouTube metadata request per track, in the background)';
        const note = document.createElement('div');
        note.id = 'sm-artist-note';
        note.className = 'sec-help';
        note.textContent = 'Recovers artist names a recommendation pull did '
          + 'not include, using the video credits / official channel.';
        btn.addEventListener('click', () => runArtistRecovery(btn, note));
        wrap.appendChild(btn);
        wrap.appendChild(note);
        section.appendChild(wrap);
        // Fill in the live "N tracks have no artist" count (cheap, read-only).
        refreshArtistNote(note);
      }
    }
    $settingsSections.appendChild(section);
    if (section.__needsLibRender) renderLibPathsList();
  }
}

async function openSettings() {
  closeAllPopovers();
  hidePopup();
  // Show the modal IMMEDIATELY (with whatever is cached) instead of awaiting
  // network fetches first: if the API is slow (e.g. cover-art fetches hold the
  // browser's connection pool) the Settings button must still visibly respond,
  // never look dead. Data refreshes re-render in place once it lands.
  settingsDirty.clear();
  clearTimeout(settingsSaveTimer);
  setSaveState('', '');
  renderSettingsModal();
  $settingsModal.classList.add('show');
  document.getElementById('settings-backdrop').classList.add('show');
  const openSeq = ++settingsOpenSeq;
  if (!settingsData) {
    try { settingsData = await loadSettings(); }
    catch {
      if (!settingsData) {
        settingsData = { defaults: {}, current: {}, schema: {}, sections: [] };
      }
    }
  }
  try { await loadLibPaths(); } catch { /* keep defaults */ }
  // Only refresh if the modal is still open and no edit is pending — never
  // clobber what the user already started typing.
  if (openSeq === settingsOpenSeq && settingsOpen() && !settingsDirty.size) {
    settingsDirty.clear();
    renderSettingsModal();
  }
}
let settingsOpenSeq = 0;

function closeSettingsModal() {
  settingsOpenSeq++;            // invalidate any in-flight open refresh
  clearTimeout(settingsSaveTimer);
  // Commit (and save) whatever is open before the modal goes away: a typed
  // value is never lost, and a cleared numeric box is restored.
  commitOpenSettingsInputs();
  $settingsModal.classList.remove('show');
  document.getElementById('settings-backdrop').classList.remove('show');
}

document.getElementById('btn-settings').addEventListener('click', (e) => {
  e.stopPropagation();
  openSettings();
});
document.getElementById('sm-close').addEventListener('click', closeSettingsModal);
document.getElementById('settings-backdrop').addEventListener('mousedown', closeSettingsModal);

// Clicking anywhere in the modal that is not the focused field commits it
// (mousedown on a non-focusable element does not always blur an input), so a
// value typed into a box is saved even when the next click stays in the modal.
$settingsModal.addEventListener('mousedown', (e) => {
  const active = document.activeElement;
  if (!active || !active.dataset || !active.dataset.skey) return;
  if (active.type === 'checkbox') return;
  if (e.target === active) return;
  if (active.contains && active.contains(e.target)) return;
  commitSettingInput(active.dataset.skey, active);
});

/* Restore to Defaults: clear every persisted override and re-render. */
document.getElementById('sm-restore').addEventListener('click', async () => {
  settingsDirty.clear();
  clearTimeout(settingsSaveTimer);
  try {
    await fetchJSON('/api/settings/reset', { method: 'POST' });
    settingsData = await loadSettings();
    libDrafts = [];
    renderSettingsModal();
    setSaveState('restored to defaults', 'saved');
  } catch (err) {
    setSaveState(`restore failed: ${err.message}`, 'error');
  }
});

/* Clear All App Data — strict non-destructive: only this modal's copy states
 * it; the backend guarantees no file I/O on this path. Confirmation is an
 * in-page modal (like the bulk-expand warning), not a browser-native popup. */
let clearWarnCallback = null;

function clearWarnOpen() {
  return document.getElementById('clear-warn').classList.contains('show');
}

// Open the Clear All App Data confirmation. Resolves `true` when the user
// proceeds (Enter / the Clear All Data button), `false` on cancel (Esc /
// Cancel / clicking the backdrop).
function confirmClearWarn() {
  return new Promise((resolve) => {
    document.getElementById('clear-warn').classList.add('show');
    document.getElementById('clear-warn-backdrop').classList.add('show');
    clearWarnCallback = resolve;
  });
}

function closeClearWarn(proceed) {
  document.getElementById('clear-warn').classList.remove('show');
  document.getElementById('clear-warn-backdrop').classList.remove('show');
  if (clearWarnCallback) {
    clearWarnCallback(Boolean(proceed));
    clearWarnCallback = null;
  }
}

async function clearAppDataFlow() {
  const proceed = await confirmClearWarn();
  if (!proceed) return;               // Esc / Cancel — nothing is cleared
  showLoading('clearing app data…');
  try {
    await fetchJSON('/api/app/clear', { method: 'POST' });
    await resetAppAfterClear();
    showToast('app data cleared — starting fresh');
  } catch (err) {
    showToast(`clear failed: ${escapeHtml(err.message)}`);
  } finally {
    hideLoading();
  }
}

document.getElementById('cw-ok').addEventListener('click', () => closeClearWarn(true));
document.getElementById('cw-cancel').addEventListener('click', () => closeClearWarn(false));
document.getElementById('clear-warn-backdrop')
  .addEventListener('mousedown', () => closeClearWarn(false));

/* Delete-session confirmation — same shared .ew-* in-page modal design as the
 * bulk-expand and Clear All App Data warnings (never a browser-native popup).
 * Resolves `true` when the user proceeds (Enter / the Delete button), `false`
 * on cancel (Esc / Cancel / clicking the backdrop). */
let deleteWarnCallback = null;

function deleteWarnOpen() {
  return document.getElementById('del-warn').classList.contains('show');
}

function confirmDeleteSession(name) {
  return new Promise((resolve) => {
    document.getElementById('dw-name').textContent = name;
    document.getElementById('del-warn').classList.add('show');
    document.getElementById('del-warn-backdrop').classList.add('show');
    deleteWarnCallback = resolve;
  });
}

function closeDeleteWarn(proceed) {
  document.getElementById('del-warn').classList.remove('show');
  document.getElementById('del-warn-backdrop').classList.remove('show');
  if (deleteWarnCallback) {
    deleteWarnCallback(Boolean(proceed));
    deleteWarnCallback = null;
  }
}

document.getElementById('dw-ok').addEventListener('click', () => closeDeleteWarn(true));
document.getElementById('dw-cancel').addEventListener('click', () => closeDeleteWarn(false));
document.getElementById('del-warn-backdrop')
  .addEventListener('mousedown', () => closeDeleteWarn(false));

/* Reset the live UI to the empty post-clear database state. */
async function resetAppAfterClear() {
  hidePopup();
  state.selected = null;
  closeAllPopovers();
  state.multiSelected.clear();
  state.queueIds = new Set();
  state.queueFlagged = new Set();
  state.queue.lastStatus = null;
  state.queue.lastCompleted = null;
  state.queue.lastDestination = '';
  updateSelectionBar();
  const row = await postJSON('/api/graph/sessions', { name: null });
  state.tabs = [row.name];
  state.current = row.name;
  saveTabs();
  renderTabs();
  await loadGraph(state.current, { switching: true });
  refreshQueue();
}

/* ------------------------------------------------------------------------ */
/* boot                                                                      */
/* ------------------------------------------------------------------------ */
(async function boot() {
  showLoading('loading sessions…');
  try {
    // Preload settings so the Node Expansion count is ready and the gear
    // button opens instantly; failures simply defer to the first gear click.
    loadSettings().catch(() => {});
    const sessions = await loadSessions();
    const saved = loadSavedTabs();
    if (saved && Array.isArray(saved.tabs)) {
      // restore persisted tabs, dropping ones deleted server-side meanwhile
      state.tabs = saved.tabs.filter(
        (t) => sessions.some((s) => s.name === t));
      state.current = saved.current &&
        sessions.some((s) => s.name === saved.current)
        ? saved.current : null;
    }
    // fall back to the backend's active session
    if (!state.tabs.length) {
      const active = sessions.find((s) => s.active) || sessions[0];
      if (active) { state.tabs = [active.name]; state.current = active.name; }
    }
    renderTabs();
    if (state.current) {
      // switching=true keeps the veil up from the very first paint until the
      // restored session's canvas has finished rendering (no stale canvas).
      await loadGraph(state.current, { switching: true });
      syncBackendActive(state.current);
    } else {
      await loadGraph(null);
    }
  } catch (err) {
    setStatus(`backend unreachable: ${err.message}`);
  } finally {
    hideLoading();
    refreshQueue();   // initial queue-panel state + start polling
  }
})();

/* expose for headless testing / console tinkering */
window.__graph = graph;
window.__state = state;
window.refreshQueue = refreshQueue;

/* ------------------------------------------------------------------------ */
/* wheel-zoom resilience                                                     */
/* Two things could silently stop mouse-wheel zoom until a page refresh:     */
/*  1. G6's drag/zoom behaviors keep a shared `recordKey` set that only      */
/*     clears on keyup (or a window focus event). A key whose keyup is lost  */
/*     (e.g. holding a key while switching tabs/windows) stays recorded and  */
/*     `zoom-canvas` then never matches a plain wheel event → wheel dead.    */
/*  2. The track widget is a fixed panel over the canvas; wheel events over  */
/*     it never reach the canvas, so scrolling with the cursor on the open   */
/*     widget appears broken (refresh closes the widget and "fixes" it).     */
/* ------------------------------------------------------------------------ */
function clearG6ShortcutKeys() {
  try {
    const ext = graph.context && graph.context.behavior
      && graph.context.behavior.extensionMap;
    if (!ext) return;
    for (const inst of Object.values(ext)) {
      if (inst && inst.shortcut && inst.shortcut.recordKey) {
        inst.shortcut.recordKey.clear();
      }
    }
  } catch { /* cosmetic resilience only */ }
}

// Stale keys are cleared whenever focus is lost or the page is hidden; the
// wheel capture listener also clears them when no modifier key is physically
// held (a legitimately held modifier keeps its record so browser zoom etc.
// still behaves normally), right before G6's own wheel listener runs.
window.addEventListener('blur', clearG6ShortcutKeys);
document.addEventListener('visibilitychange', () => {
  if (document.hidden) clearG6ShortcutKeys();
});
window.addEventListener('wheel', (e) => {
  if (!e.ctrlKey && !e.shiftKey && !e.altKey && !e.metaKey) {
    clearG6ShortcutKeys();
  }
}, { capture: true, passive: true });
window.addEventListener('focus', clearG6ShortcutKeys);

// Forward wheel over the track widget to the canvas so zoom works even when
// the cursor is over the widget (it has no scrollable content of its own).
$popup.addEventListener('wheel', (e) => {
  const dom = graph.getCanvas().getContextService().getDomElement();
  if (!dom) return;
  e.preventDefault();
  dom.dispatchEvent(new WheelEvent('wheel', {
    deltaX: e.deltaX, deltaY: e.deltaY, deltaMode: e.deltaMode,
    clientX: e.clientX, clientY: e.clientY,
    ctrlKey: e.ctrlKey, shiftKey: e.shiftKey, altKey: e.altKey,
    metaKey: e.metaKey, bubbles: true, cancelable: true,
  }));
}, { passive: false });
