# Pointer and typography recipes

Read the section matching the task. These systems share stable hit geometry and transform-based rendering, but their sources of motion and idle behavior differ.

## 3. Holographic cube trail: a history, not a particle simulation

### Geometry and light

The reference demo is empty except for a very pale lavender #F5F7FF surface and the effect. An embedded version can have a transparent background and preserve all existing content. The container fills its parent, clips overflow, and has perspective 1000px with a centered origin.

Every cube has the same physical dimensions and orientation: 200px per side, rotateX(7deg) rotateY(45deg). The cube does not turn, grow, or face the direction of travel. Position an outer wrapper at a sample, center the box on it, and keep an inner preserve-3d layer with six square faces. With d=size/2:

| Face | Transform | Rainbow gradient direction | Opacity weight |
| --- | --- | --- | --- |
| Front | translateZ(d) | 45deg | 1 |
| Back | translateZ(-d) rotateY(180deg) | 225deg | .2 |
| Right | rotateY(90deg) translateZ(d) | 135deg | .6 |
| Left | rotateY(-90deg) translateZ(d) | 315deg | .3 |
| Top | rotateX(90deg) translateZ(d) | 90deg | .9 |
| Bottom | rotateX(-90deg) translateZ(d) | 270deg | .15 |

Each fixed gradient has evenly distributed stops #FF0000, #FF8000, #FFFF00, #00FF00, #00FFFF, #0080FF, #8000FF. Keep back faces visible. Use square corners, border-box sizing, a broad white inset glow (0 0 100px at the 200px size), and subtle outer white glow (0 0 10px rgba(255,255,255,.5)). Scale glow with size. No dark outlines, ground shadow, whole-cube blur, or animated gradient is needed.

For current history length N and newest-first index i, r=i/N, default e=r²:

```text
faceOpacity = clamp(.8*.7*(1-e)*2*(1-.5*r)*faceWeight,0,1)
```

Apply opacity to each face only; do not multiply by a second cube opacity. This both preserves translucent depth and avoids flattening the 3D wrapper. Offer linear, ease-in, ease-out, and ease-in-out age easing, with ease-in default. Recalculate for the current N while filling, not a presumed full 30. Clamp after editable intensity changes. Optional solid-color mode replaces the face gradients while preserving weights, glow, and behavior.

### History and input

Start empty. On fine-pointer movement, calculate container-local coordinates from current geometry and accept a new sample after about 8px from the last accepted position. A null previous sample makes the first in-bounds event valid even at the origin. Prepend the accepted position, retain at most 30, and update ages. Older cubes remain at their original sample locations and full size.

Stopping freezes all positions and opacity indefinitely. There is no timed expiration, idle spin, chasing, or continuous emission. Leave, pointer cancellation, and window blur immediately clear both history and pending pointer work; re-entry starts fresh.

Use one passive movement listener and at most one queued animation frame. Recycle bounded cube elements where useful; placement transforms belong to the outer wrappers. Do not rerender a surrounding page on each movement. Recompute coordinates after container movement, scrolling, or resizing.

Expose size, trail cap, threshold, angles, perspective, base opacity, intensity, easing, edge glow, background, and solid color. At the default cap keep rendered cubes ≤30. A visual-editor preview without pointer interaction should show a centered cube and fill its assigned frame.

### Integration and fallback

All decoration is aria-hidden, nonfocusable, and pointer-transparent. Native links, selection, scrolling, and focus must work through an embedded effect. Cursor replacement is optional and confined to the enabled standalone demo; retain native cursors on content pages and in fallback modes.

Narrow-screen size can be clamp(80px,20vw,200px), with proportional glow. Touch-only and reduced-motion modes show a single static centered cube and preserve normal interaction. If CSS 3D is unavailable, use a static gradient square or omit the decoration.

**Inspect:** six-face depth, fixed orientation, unchanged sample positions, tail opacity while filling, fast/slow and curved paths, 30-item cap, exact freeze, immediate clearing, clean origin re-entry, changed container coordinates, and static fallback.

## 8. Full-screen menu: choreography plus a stable target

### Composition and separate motion layers

Reference styling: white MENU pill at top-right, 20px insets, black 14px semibold label, padding 10px 16px. An opaque white overlay contains a black CLOSE pill in the same place, large black main links, and four smaller footer links. The standalone background can be luminous abstract blue; an integration preserves the underlying page.

Main defaults: Solutions, About, Contact; clean sans-serif around 120px, weight 400, line-height 1, -2px tracking, 40px left inset, 12px row gaps, grouped near vertical center. Small footer links default to LinkedIn, Instagram, Terms, Privacy, around 18px with 40px margins. Keep all content and destinations editable.

Use separate layers for the moving panel, each row's clipped entrance/exit, the row's hover shift, and the shared image preview. Each row's hit area includes the available whitespace to the right. The text can move ~1em without changing the hover boundary or neighboring layout.

### Opening and closing

Opening: slide the surface down from above in .6s, cubic-bezier(.22,1,.36,1). After it settles plus ~60ms, reveal rows top-to-bottom, 100ms apart, each from -32px and opacity 0 to rest over .4s. Clip text to a stable reveal area. Coordinate footer links with the sequence.

Closing: immediately hide the preview and stop its tracking; footer links fade/down 12px over .15s. Remove main rows in reverse order with 100ms stagger, moving upward by one row height over .45s using cubic-bezier(.64,0,.78,0). After labels clear, slide the surface up over .5s. Remove the overlay only after exit is done.

Model opening/closing explicitly. A close during entrance must cancel or retarget that entrance; repeated close commands must not accumulate timelines. Reopening must not apply stale exit callbacks. Restore the underlying page at its prior scroll position.

### Preview and hover

Only the active label shifts right, over a zero-bounce .6s spring. Other labels retain position and opacity. One decorative preview, approximately 300×200px with 8px corners, centers horizontally on the pointer with its top at pointer y. It follows within viewport bounds, sits above text, and never captures events.

One configuration maps each row to local artwork: cyan-to-navy ribs, luminous blue curves/pale pink highlights, and an inky textured blue glow are the source set. Preload on open; keep the last ready preview when switching. A .4s spring with slight bounce can soften its position/scale change, but must not create a blank frame. Hide it outside main rows. Touch disables the preview and uses one-tap links.

### Modal semantics and fit

Use a real button with aria-expanded/aria-controls, a labeled close button, and real navigation links. On open, move focus into the menu, contain focus, make the page underneath inert, and suspend background scrolling. Escape closes; completion restores focus to MENU. A destination choice closes and navigates while preserving appropriate anchor focus. Preserve normal link semantics, including modifier-key actions.

Keyboard focus provides label emphasis and a visible indicator. The preview is aria-hidden. Narrow layouts scale typography/insets, wrap footer links, and allow the overlay itself to scroll on short screens. Reduced motion makes links available immediately, without sliding, stagger, or animated pointer following. On close/unmount, cancel timers, listeners, and pending frames and release background interaction state.

**Inspect:** each hover, rapid switching, preview edges, stable whitespace hit areas, leaving, close during entrance, reopen during exit, focus containment/return, Escape, short-screen scrolling, touch, and reduced motion.

## 9. Numbers loader: discrete editorial rhythm

### Reference rhythm

Use real white text, Space Grotesk 300, about 200px/1em at wide sizes. The viewport is otherwise empty. No percent sign, progress bar, labels, border, or decorative graphic is part of the visual. One two-digit value appears near the bottom, about 20px from edges, progressing through six horizontal positions by jumps rather than sliding.

| Time | Value | Position | Background |
| --- | --- | --- | --- |
| 0 | 00 | 1 | #000000 |
| ~.65s | 38 | 2 | #004FFF |
| ~1.65s | 50 | 3 | #000000 |
| ~2.65s | 68 | 4 | #004FFF |
| ~3.65s | 89 | 5 | #000000 |
| ~4.65s | 99 | 6 | #004FFF |
| ~5.25s | Fade out over .6s | 6 | Reveal underlying page; standalone ends black |

Background changes are hard switches during the sequence. The final dismissal is a smooth non-bouncy fade. The staged numbers are a designed animation, not measured download progress.

### Character masks

Keep two separate fixed clipping windows on one baseline. At 200px type, each is approximately 128×200px. Outgoing and incoming digits travel horizontally behind their own right edges. Outgoing: resting x, then ~67px, then ~118px relative to the window's left edge. Incoming: ~118px, then ~67px, then rest. Scale the positions with type size. This is neither a vertical odometer nor just an opacity swap.

Begin the first change around .3s, then changes one second apart. Advance masking poses about .12s apart with overlapping .3s zero-bounce spring transitions. Coordinate the position/background jump near the end of each digit change so the incoming pair resolves in its next position. Keep pair geometry constant during a transition.

Resolve six responsive positions, type size, and clipping widths together. Both digits, especially final 99, must fit within viewport/safe-area bounds at the narrowest screen. Preserve the six-step rhythm; do not crop the pair or create a horizontal scrollbar.

### Lifecycle and readiness

Expose values, times, colors, font size, spacing, start/replay, and onComplete. Play once per request. Replay is an explicit demo action, not an automatic website loop. One accessible Loading status replaces per-digit announcements.

For real content loading, combine readiness with a bounded timeout/failure path so presentation cannot indefinitely block the page. A ready reduced-motion page should reveal promptly without jumps, digit movement, or black/blue alternation. Clear animation handles and restore scrolling and interaction on completion, cancellation, or unmount.

**Inspect:** every milestone, horizontal slicing, hard switches, final fade/callback once, replay cleanup, right-edge fit, early cancellation/readiness, and reduced motion.

## 10. Scatter-text links: deterministic controlled disorder

### Shape and motion

At rest, uppercase links and a leading right arrow form crisp straight lines. Only the active link scatters. Name and descriptive text stay still but dim with inactive links to .15 opacity. Dim individual siblings, never an ancestor of the active link. One active item is shared by the group.

Use stable link wrappers and inline visual character spans; transform around character centers. Visible overflow is required. Moving glyphs must not change layout, clickable dimensions, or hover state. Provide one complete accessible link label and aria-hide decorative split spans.

All characters animate simultaneously with .6s zero-bounce spring transitions, no delay. Hold the pose while active; return smoothly on leave. Retarget current transforms on rapid switching. Keep pose data separate from labels, and make replacement poses deterministic and balanced enough that the word stays recognizable.

Reference poses at 68px, tuples `(dx,dy,rotation)` including the arrow first; convert dx/dy to em by dividing by 68:

```text
→INSTA:
(-15,-23,-28),(-16,20,21),(-3,-19,-17),(-7,20,-12),(-3,-19,24),(-8,15,15)
→CONTACT:
(-14,-27,-34),(-9,12,18),(-1,-16,-23),(1,16,18),(-3,-16,-11),
(-3,16,9),(-2,-19,10),(17,7,16)
→TIKTOK:
dy: [-24,19,-13,12,-13,13,-13]
rotation: [-30,16,-7,7,-12,15,-13]
dx: arrow -16, final K about +15, small balanced intermediate offsets
→X:
arrow (0,-25,-28), X (0,14,19)
```

### Reference composition and access

The demo uses #004FFF and white, centered in a full-height section about 700px wide. Five rows, gaps about 8px: `VERONICA | G`; `WEB | & | UX | DESIGN`; `CREATIVE | TECH`; `→INSTA | →CONTACT`; `→X | →TIKTOK`. Use Space Grotesk 500 around 68px/1em, with Space Mono 400 for CREATIVE/TECH. Scale the composition and scatter distances together on narrow screens.

Keyboard focus produces the same emphasis with a visible focus indicator. Define focus/hover precedence so a focused link remains usable when a pointer crosses the group. Touch retains straight one-tap links. Reduced motion leaves all text still and fully readable. Integration applies only to the chosen link group and preserves the host design.

**Inspect:** repeatable poses, recognizable words, inactive opacity, stable hit bounds through glyph gaps, rapid switching, focus/leave behavior, no clipped letters, narrow-screen fit, touch, and reduced motion.
