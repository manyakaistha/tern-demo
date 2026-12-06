# Motion, geometry, and runtime contracts

Read when building interaction state, spring behavior, pointer/scroll mapping, or a generated rendering pipeline. Apply only the relevant mechanics.

## Choose a source of truth

Separate content/configuration, measured layout, generated resources, interaction state, and rendered output. An input changes state; a renderer projects state into visuals. Avoid simultaneous CSS and JS ownership of the same transform.

| System | Source of truth | Important invariant |
| --- | --- | --- |
| Scroll scrub | Current normalized progress or accumulated user distance | Same input produces the same output; stopping holds |
| Trail | Accepted samples, newest first | Positions remain fixed; age changes only as history changes |
| Physics | Position, velocity, spring offsets, simulation time | Forces explain movement; frame rate does not change the feel |
| Circular gallery | Unbounded item position and target | Modulo affects presentation, not continuity of logical state |
| Ordered overlay | Explicit lifecycle and one active timeline | Closing/reopening cannot leave competing tasks |
| Character hover | Active item and fixed pose data | Stable layout and repeatable destinations |

For a menu, use states such as `closed`, `opening`, `open`, and `closing`; decide how each input transitions between them. Cancel or retarget current work when interrupted. Use a cancellation token or equivalent if asynchronous asset loading or animation completion could apply stale state after closure.

## Coordinates and transform ownership

Pointer positions should be relative to a current container rectangle: `x = clientX - rect.left`, `y = clientY - rect.top`. Update cached geometry when scrolling or layout can invalidate it; a page-relative coordinate is wrong for a moved container.

Keep distinct units explicit. For a canvas with CSS dimensions W×H and backing ratio dpr, size its buffer to W·dpr and H·dpr, then set the transform once to dpr. Keep pointer/layout coordinates in CSS pixels. Sprite sampling resolution and physical simulation units are independent from canvas display DPR.

Use nested layers when transformations have different roles:

```text
layout anchor
  positioning layer: translate to anchor or pointer sample
    response layer: rotation, spring squash, or hover displacement
      visual layer: sprite, six 3D faces, or split-character reveal
```

Transform order matters: translating to a contact point then squashing about that point differs from scaling a centered sprite. A right-edge hinge needs `transform-origin: right center`; a shared card baseline needs bottom-corner origins and the same perspective origin. Preserve these geometric invariants while refactoring.

CSS 3D can be flattened by grouping properties on a preserve-3d ancestor, including opacity below 1 and filters. Apply cube translucency and glows to faces. Keep clipping on an appropriate outer container. Verify the actual DOM rendering rather than assuming a wrapper's transforms preserve depth.

## Springs and frame-rate independence

A simple target spring uses semi-implicit Euler:

```js
function springStep(x, v, target, k, damping, dt) {
  const acceleration = -k * (x - target) - damping * v;
  v += acceleration * dt;
  x += v * dt;
  return { x, v, acceleration };
}
```

Run this inside a bounded fixed-step accumulator when stiffness or coupled forces demand it. Pick the step for the actual model: the field uses substeps no larger than 8ms; the bag uses 1/240s. Cap elapsed wall time before accumulating so a suspended tab does not cause a huge catch-up. Reset the timestamp when resuming visibility. Clamp physical limits and handle contact separately from a spring target.

For a follower calibrated as `x += (target-x)*alpha` at 60Hz, a time-aware equivalent is:

```js
const alphaDt = 1 - Math.pow(1 - alpha60, dtSeconds * 60);
x += (target - x) * alphaDt;
```

Do not apply that formula independently to every coefficient of a discrete momentum spring and assume equivalence. Run the specified recurrence at a fixed 1/60s step, or use a properly derived continuous model.

Separate elasticity from tracking. A zero-bounce text shift should not acquire arbitrary underdamped wobble. A weighted carousel can overshoot a little; a scroll-selected frame should not ease past its requested integer view. Clamp meaningful ranges without leaving a large outward velocity that immediately destabilizes the next frame.

Use positive modulo for negative logical positions:

```js
const mod = (x, n) => ((x % n) + n) % n;
const circularOffset = (i, pos, n) => mod(i - pos + n / 2, n) - n / 2;
```

## Event-driven frame scheduling

Request at most one pending frame for coalesced pointer or scroll input. A physics frame can schedule its successor while motion remains. A direct-mapped effect needs a new frame only for input, geometry, or preference changes.

Stop after all relevant velocities and errors are below useful thresholds and there are no pending ripples or timed transitions. Include individual follower errors in a carousel's settled check. An intentionally breathing scene, such as the bag's small idle breeze, is an exception: run it only while visible and motion is permitted. Do not add idle motion to a design specified to freeze.

On hidden tabs or offscreen sections, pause simulation/rendering and decorative media. Resume with a fresh timestamp and a defined state policy. On cleanup, cancel pending frames, timers, observers, subscriptions, pointer capture, and listeners. Avoid setting component state after unmount.

## Input must match the interaction

- Decorative pointer effects use passive movement listeners and `pointer-events: none` visuals.
- Horizontal drag areas should normally preserve vertical touch scrolling with `touch-action: pan-y`. Distinguish a drag from a click; handle `pointercancel` and lost capture.
- Custom interactive canvas hit tests need an equivalent keyboard selection model, a visible keyboard-only selection affordance, and a useful description.
- A hover effect uses a stable parent hit area, even when characters or images move outside it. Decorative children should not capture the pointer.
- A modal menu owns focus and background scrolling for its open lifecycle. A carousel, chair overlay, or hero does not inherit that permission to lock the page.
- Horizontal wheel navigation should require a clearly dominant horizontal gesture and a navigation threshold. Leave vertical wheel events alone; use a nonpassive listener only where cancellation is actually needed.

Keep the last accepted pointer sample separate from the latest received position; threshold distance is measured from the accepted sample. Use an explicit null state so a first sample at (0,0) remains valid. On a trail's leave, cancellation, or blur, clear history and any queued update that could recreate it.

## Asset and layout readiness

Use a useful poster or finite/static composition while enhancing. Font readiness affects measured titles, scene clearance, wordmark width, and scroll height. Recompute dependent geometry after fonts settle; do not gate every page behind an indefinite font wait.

Reserve image/video dimensions so loading does not change geometry unexpectedly. Decode frame sequences ahead of rapid switching; retain the last ready frame on a slow or missing request. Generated sprites belong in a cache built during layout. Use keys that contain every property affecting the pixels, or invalidate the relevant cache when those properties change.

For blurred transparent sprites, blur premultiplied RGBA and unpremultiply afterward to avoid dark/colored fringes. Pad the offscreen buffer for both the shape and blur. A low-resolution cached sprite can deliberately produce coarser grain; it should not accidentally blur the text or entire page.

Use ResizeObserver for container changes and specific media/font events for readiness. Coalesce rebuilds, avoid observer feedback loops, and preserve current logical selection, scroll anchor, or resting object identity. A resize is not a new visit.

## Reduced motion and fallback are explicit states

Listen for preference changes when the component remains mounted. Cancel existing motion before entering the static state; remove stale transforms or opacity that could leave content hidden. Keep meaningful selection and actions available.

Touch-only fallback differs by purpose: a decorative cube can become a centered static object; a carousel still needs touch navigation; a text link should open on one tap. Do not apply a universal “disable touch” rule.

For staged loaders, expose one Loading status and a completion callback. Real readiness and a bounded error timeout must govern access to the page. On dismissal or unmount, restore scrolling, focus behavior, and interaction state even if an asset request failed.

## Validate the mechanism, not just the frame

Test the characteristic failure for the selected system: hold a scroll-scrubbed view still, freeze a cursor trail, cross a carousel wrap backward, interrupt a menu entrance with close, resize an infinite page midway, and load a chair with one missing frame. Also inspect the static composition and accessible state. Record what was actually exercised and what remains unverified.
