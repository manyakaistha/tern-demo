# Scroll and spatial systems

Read the matching section for circular document scrolling, scroll-selected product frames, a perspective carousel, or a hinged media reveal. Share logical input where appropriate; keep each effect independently usable.

## 4. Circular landing page: bounded repetition and continuous meaning

### Design and render the finite page first

Build one complete semantic page with editable content and reserved media dimensions. The source furniture direction uses white, a fine pale-magenta grid, an enormous black BLOK wordmark, an orange “Furniture that smiles” tagline, a bold introduction, an asymmetric numbered/priced furniture gallery, and final contact links. The technique also applies to another existing brand without replacing its design.

Put seam breathing room inside the page. The interval from final section to next opening needs the same care as other section spacing. Use one data source for all visual copies; matching the outer height alone is insufficient if internal media, text, or margins differ. Lazy-load noncritical product images while reserving their dimensions.

Enhance to exactly three copies: before, canonical middle, after. Fixed controls and decorative overlays live outside the repeated track. Reuse media URLs and reserve geometry. Measure H as the actual distance between consecutive copy starts, including spacing; do not infer it from viewport height or rounded content height.

### Initialization and recentering

Keep a usable finite page available until enhancement is ready. After font/layout readiness, initialize a genuinely new visit at scrollY=H, before revealing the enhanced track. Do not show a first-to-middle jump or leave the screen empty while waiting. Initialize once, preserving intentional anchors and browser history restoration.

With viewport height V, enable this scheme only if H>2V. Otherwise the document's end can be reached before the recenter threshold; use the finite version and recheck after layout changes.

Listen passively to native document scroll and coalesce work through one pending animation frame:

```text
safe band: [.5H,2.5H]
while y<.5H: y+=H
while y>2.5H: y-=H
```

Correct instantly, including on a site with smooth-scroll CSS. Preserve the full residual offset. Normalize unusually large changes by whole H multiples. Do not snap to a section top, animate the track, crossfade copies, lock scrolling, or intercept wheel/touch momentum.

Track programmatic correction displacement so it does not count as user motion or trigger a correction loop. Do not blindly discard an arbitrary next scroll event: a coalesced event can also contain real movement. Maintain a physical baseline after correction and account for only the known internal jump.

### Logical distance and changing geometry

Accumulate actual user movement into logicalScrollY. An internal ±H correction leaves that value unchanged. An overlay can then read continuous input across a wrap; keep it mounted once, outside the repeated track. The loop must also work without any overlay.

Observe copy geometry with ResizeObserver and remeasure after fonts, media, orientation, and breakpoint changes. Preserve a recognizable content anchor and its viewport offset, then locate its equivalent using new geometry. A fractional whole-page offset is only a fallback when no stable anchor exists. Never use a stale H or repeatedly return the user to the opening.

Keep a patterned background fixed behind the track or ensure its phase matches exactly at ±H. Preserve media state rather than remounting an active object on every wrap. Do not replay entrance animations merely because a copy becomes visible.

### Accessibility and ordinary navigation

There is one semantic page, one set of heading/anchor IDs, one logical link destination, and one set of live form values. Visual copies must not add repeated screen-reader content or keyboard stops. Render duplicates as presentation or inert visual copies, and do not expect an inert subtree to provide usable links.

If duplicate visuals need pointer activation, route a deliberate proxy action to its canonical item before navigation or focus; prevent the duplicate from acquiring focus. Never focus within aria-hidden/inert content. Duplicated live forms are particularly fragile: switch to the finite canonical page before form entry.

Provide a compact, keyboard-accessible “Turn off looping” control outside the track. Disabling maps the visitor to the equivalent content position on one finite page. Use finite mode for reduced motion, keyboard navigation, anchor destinations, form entry, and in-page search. Preserve browser history and focus. Suspend recentering during text selection or focused input. If these invariants cannot be implemented reliably, prefer the finite version.

Browser Find is not universally exposed to page scripts. Support known search shortcuts and a clear finite-mode control without claiming perfect detection of browser-menu search. Inert visual copies can avoid duplicate search results; verify the target environment. Without JS, render only the canonical finite page.

**Inspect:** multiple downward/upward loops, exact seam, rapid reversal, long gestures, stable three-copy count, no blank strip or pattern phase jump, resize midway, delayed fonts/media, correct focus/forms, reduced motion, off toggle, and unchanged overlay angle across internal corrections.

## 5. Scroll-spun chair: asset integrity before animation

### The asset pipeline is part of the design

The reference stool has a pale wood-grain seat, glossy orange tubular legs, and a locked slightly elevated camera. Prepare 26 changing viewpoints, not one image rotated in the page. Every frame needs the same square canvas, scale, object center, transparent padding, lighting, and geometry. A cutout object on a quiet background is the composition; an integration keeps the surrounding site's own design.

For image-to-video production:

1. Prepare one clear square image of the whole stool, with about 15% margin on all sides, against an even contrasting background without that key color in the product. No site text or turntable platform.
2. Generate a short square turn with a fixed camera, centered product, steady 360° rotation around its upright axis, consistent shape/materials/light, and matching start/end orientation. Generate candidates only when needed and tool availability permits.
3. Watch front, side, and back. Reject invented parts, changing leg counts, bending, camera movement, cropping, or incomplete turns. Trim to exactly one revolution without holds; call its duration T. Do not blend mismatched geometry into a fake loop.
4. Remove background across the complete clip and inspect both light/dark backgrounds and checkerboard alpha. Remove spill and detached floor shadow. Keep a fixed canvas/crop. Use PNG RGBA or a transparent master format. Ordinary H.264 MP4 is not a transparent cutout source.
5. Sample exactly 26 moments: t=i*T/26 for i=0…25. Exclude endpoint T. A six-second turn ends its website sampling at about 5.769s. Use roughly 960px square for a 480px display if appropriate. Name chair-01…chair-26 in order.
6. Optimize to transparent WebP where supported, retain full masters separately, and inspect forward, reverse, and 26→1. Dimensions and padding must be identical. Produce a separate composited MP4 only if a conventional preview is needed.

Use a controlled 3D model when exact geometry matters or generated video is inconsistent. For the source Blender calibration: group the modeled stool under an Empty on its centerline, fixed camera/lights, transparent film and PNG RGBA, 960×960. Animate only vertical-axis rotation 0° at frame 1 to 360° at 157, linear interpolation, 26fps; render 1…156 for a six-second transparent master. Take frames 1,7,13,…151 as the 26 website views. Frame 157 is a duplicate endpoint and is not exported.

If the needed media tools/model are unavailable, state the dependency and finish the local sequence loader, poster/fallback, configuration, and extraction workflow that can be completed. Do not label an approximate image or incomplete turn as the finished consistent frame set. If writing an extraction script, run it against the actual master and validate count, ordering, dimensions, and alpha.

### Presentation and direct mapping

Use a local ordered asset list and one image element or small canvas. Show chair-01 promptly. Center a pointer-transparent fixed square overlay, roughly 480×480 at a 1200×750 desktop reference; reduce to about 180–240px on phones. Keep all rotated edges visible. Standalone: enough native scroll distance for scrubbing; no unnecessary background copy/cards. Embedded: preserve the page content and interaction.

```js
const frameIndex = ((Math.floor(logicalScrollY / 20) % 26) + 26) % 26;
```

One view per 20px, one revolution per 520px. Update only when the integer index changes. Stop means hold indefinitely; reverse scroll retraces. Do not autoplay, crossfade duplicate chairs, ease the index, or follow the cursor. A finite page can use its normal scroll distance; a circular page supplies logical user distance excluding recenter corrections.

Decode frames before rapid use, retain the last ready frame if another is slow/missing, and never blank the object while swapping. Expose ordered assets, pixels/view, overlay geometry, and optional overall tilt. Tilt around 2°→30° over an explicitly defined finite progress range is separate from the actual viewpoint spin; give positioning, tilt, and inner frame their own layers. A circular page needs an explicit tilt policy rather than accidentally deriving it from physical resets.

Pause update work while hidden. Reduced motion or data-saving mode uses one still poster. Give one useful accessible description or hide purely decorative content; never announce every frame.

**Inspect:** consistent actual geometry, real alpha, all 26 assets, forward/reverse/hold, 26→1, missing/slow views, no angle jump at a page recenter, mobile fit, pointer transparency, and poster-only mode.

## 6. Editorial 3D carousel: projection, weight, and a common baseline

### Composition and responsive geometry

The source is black #000 with a minimal full-width, roughly viewport-high stage and eight cohesive crimson/orange-red/black portrait images. There is no autoplay, heading, arrow, or dot UI over the work. Store src, descriptive alt, category, and title in one array; support five or more entries. Local media uses 3:4, object-fit cover, 4px corners, #1A0203 fallback.

Warm off-white text #F4ECE8 sits inside each card: uppercase category 9–11px/.2em/60% opacity; title 17–26px/1.05/-.02em; two-digit tabular number 9–11px/.14em. Pad 14–26px, category/title gap 6px. A bottom gradient reaches rgba(10,0,0,.75), plus a soft radial vignette; text stays above both. Only the central text is fully visible.

For stage W,H, card C=min(.25W,.56H,440px), or .34W below ~640px. Height=4C/3, shared baseline B=H/2+height/2. Perspective P=900 with origin 50% B. Right cards hinge bottom-left; left cards hinge bottom-right. This keeps their bottoms aligned while receding. Mask stage edges 0→20% and 80→100%; on mobile use 0→8% and 92→100%.

### Circular offsets and projected gaps

Keep unbounded logical pos and target in item units. For item i and count N:

```text
o = positiveModulo(i-pos+N/2,N)-N/2
a = abs(o), sign = o<0 ? -1 : 1
scale = 1-min(a,3)*(mobile?.26:.12)
angle = (12a+5a²)*.65 degrees
z = -a²*C*.12
gap = C*(mobile?.07:.09)
```

Use continuously changing values, not fixed slot classes. Equal world-space x gaps project unevenly. Solve screen anchors A[0…4] from A0=-C/2. For slot n, evaluate its scale, z, positive angle θ in radians, w=C*scale:

```text
F = A[n]
Xh = F*(P-z)/P
projectedWidth = ((Xh+w*cos(θ))*P/(P-z+w*sin(θ)))-F
A[n+1] = F+projectedWidth+gap
```

Interpolate A(a) for fractional slots; Xh=A(a)*(P-z)/P; x=sign*(Xh+C/2). From centered initial placement, transform translate3d(x,0,z), rotateY(sign*angle), scale(scale) about the chosen inner-bottom hinge. Recompute anchors on stage resize without resetting selection. Perspective and hinge are part of this calculation; do not replace them with a centered-origin flex row.

Default depth styling: a<.5 is sharp and fully bright. Outside that zone, blur is min(a,3)*1.8px up to a=1 and min(a,3)*3.4px farther out; brightness=1-min(a,3)*.2. Opacity stays 1 to a=2.2 then reaches 0 by 2.8. Nearer cards stack higher. Text opacity=max(0,1-1.8a), translating down up to 10px as it fades. Contain overlays/blur per card, not on the whole track.

**Five-item boundary:** with N=5 the antipode is a=2.5, inside the nominal 2.8 fade. To satisfy invisible wrapping, move the fade end just inside N/2 (adjust its start accordingly), or use bounded visual copies with a correct hidden handoff. Do not let the shortest-offset sign flip while a card is visible. The eight-item defaults alone do not solve every collection size.

### Drag and spring calibration

Use primary-pointer capture on the stage, a grabbing cursor, no native image drag/text selection, and touch-action pan-y to keep vertical page scrolling. Handle up, cancellation, and lost capture. Let spacing=A1+C/2:

```text
dragPos = startPos-dx/(spacing*1.1)
60Hz drag follow: pos+=(dragPos-pos)*.2
pointerVelocity = .6*previous+.4*latest  // px/ms
projected = dragPos-pointerVelocity*280/spacing
target = round(clamp(projected,pos-3,pos+3))
```

Retain the change in pos as release velocity. The reference settled spring at 60Hz is:

```text
velocity += (target-pos)*.026
velocity *= .89
pos += velocity
```

Use a fixed simulation timestep or a properly equivalent continuous spring. Snap exactly when distance and velocity are both <~.0003. Each card follows pos independently: center rate .32, nearest pair .20, next .13, outer .10 at 60Hz. Derive circular offsets from each follower. Convert rates for dt or run them at the same fixed step. Include all follower errors when deciding to sleep.

Fast motion presses the track back: scale=1-min(1,abs(velocity)*10)*.035, origin at the shared baseline. This restores to 1 as movement settles; do not introduce dramatic zoom.

### Navigation and resilience

Click a visible side card to its nearest equivalent logical index using the same spring. Suppress click after horizontal drag exceeds 4px. Focused stage: ArrowRight/Left moves one. Horizontal trackpad gesture: require abs(deltaX)>abs(deltaY) and about 8px, debounce ~350ms; leave vertical scrolling alone.

Give the stage a collection name, keyboard focus indicator, aria-roledescription carousel, and concise instructions. Expose active title/position and announce politely only after settling. Avoid focus in aria-hidden off-center cards. Reduced motion updates selection directly, without inertia, overshoot, lag, or track compression, while keeping all navigation methods.

Use ResizeObserver, reserved aspect ratio, prompt active/nearby loading, image fallback, visible-only animation, hidden-tab pause, and cleanup. Without JS/3D use a finite readable gallery. Phones keep portrait proportions with ~15px title and 8px labels. Clip the stage, not the page.

**Inspect:** shared bottoms and equal projected gaps in motion, gentle/flick releases, followers settling, both wrap directions including N=5, click suppression, wheel axis handling, resize mid-motion, mobile vertical scrolling, settled announcements, missing media, and no idle frames after rest.

## 7. Scroll-driven door: one fixed hinge and a stationary reveal

### Editorial composition

The source footer uses #FAFAFA, black Public Sans, a generous content width up to 1440px, a ~38px two-line heading, newsletter left, two link columns right, and small gray monospace labels. A still oversized Create wordmark, weight 700, roughly 512px wide-desktop font size, -.1em tracking, .8em line-height, fits the full content width without wrapping/cropping. Integrations preserve the existing footer.

Near the wordmark's top edge at about one quarter of its width, place a small media rectangle. At a 1400px content width it is about 168×105, ratio 1.6. Scale both position and size with the wordmark. Keep the assembly above the wordmark without changing text flow.

### Layers and mapping

Use a perspective wrapper (~390px at the reference media size), a stationary clipped local video/poster or still image, and a separate opaque square-corner black door. Door origin is right center; rotate only the door. Its left edge swings toward the viewer and rightward. Keep both faces black and visible beyond 90°. Clip media to its own rectangle while allowing the door to extend outside it. Avoid horizontal page overflow in the fully open state.

```text
p = clamp((viewportHeight-windowTop)/(viewportHeight+windowHeight),0,1)
default angle = p<=.5 ? 2p*157 : 2(1-p)*157
stay-open angle = min(2p,1)*157
```

At p=0 the window top meets the viewport bottom; at .5 its center meets viewport center; at 1 its bottom leaves the top. Map linearly, continuously, reversibly. Stop means hold. Do not run a time-based entrance, pin the footer, hover-trigger the door, or force a final close when the document cannot scroll farther.

Expose max angle, hinge, perspective, color, media, and optional stay-open mode. Scale perspective with media dimensions for consistent apparent depth. Changing hinge requires an appropriate origin and angle sign, not only swapping a CSS label. Keep placement and hinge transforms separate.

### Usability and lifecycle

Use local compressed muted/looping/playsInline video with editable poster or a still fallback. Pause automatic media offscreen/hidden; playback failure leaves the poster. Reduced motion shows a still poster without rotating cover or automatic playback. Pure decoration is nonfocusable, pointer-transparent, and hidden from assistive technology; meaningful media gets an appropriate description.

Drive panel transform from a coalesced scroll update or the project's motion library. Recalculate after resize/fonts/layout. Clean up listeners and frames. Stack footer columns on narrow screens. Newsletter fields need real labels, a working site integration if supplied, keyboard submission, and feedback; do not fabricate successful subscription when no service exists.

**Inspect:** closed/open/partially open, fixed hinge, stationary media, black backside, forward/reverse/hold, footer's natural maximum scroll position, open-state overflow, short/mobile fit, media failure, reduced motion, and working footer controls.
