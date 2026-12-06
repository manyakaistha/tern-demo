# Material scenes: cached fruit, optics, and deforming plastic

Read section 1 for a dense procedural field with depth of field and impact response. Read section 2 for a small group of sprites coupled to a deforming translucent container. These are reference calibrations, not default styling for unrelated projects.

## 1. Peach field: material and camera form one system

### Art direction and composition

The source scene is a 100svh beige tabletop with no drawn grid. A crisp central focus row sits among larger blurred foreground fruit and small distant rows. Vertical crimson Japanese branding frames the field without becoming a canvas texture.

For a faithful source reproduction, deliver one self-contained HTML file with vanilla JS, one visible canvas, and Google Fonts as the only external resource. The original forbids external fruit images, WebGL, libraries, `ctx.filter`, and live per-pixel sprite rendering in the frame loop. Offscreen canvases are caches, not extra visible stages.

- Base `#efe5d3`; lighter radial glow `#f6efe2`, 70%×60% at 50% 42%, transparent by 75%.
- Paper tile: 200px, random gray 170–255, RGB multipliers (1,.94,.86), about 38% opaque; multiply at .28 opacity. Generate once.
- Ink `#b8132e`; Shippori Mincho B1, 800 display / 600 small; `vertical-rl`, upright glyphs. Known source glyph subset: `桃屋ピーチショップ旬の白桃・黄桃`.
- Edge inset clamp(18px,3.2vw,48px). Left: 桃屋, clamp(64px,10.5vh,150px), .06em tracking; small 旬の白桃, clamp(13px,1.7vh,18px), .5em tracking; bottom hanko with 桃. Right: ピーチショップ, clamp(30px,5.4vh,72px); small 白桃・黄桃 at bottom.
- Beige text halos of 18px, 36px, and 6px keep the type readable over fruit. Character entrance: -60px, .9s cubic-bezier(.25,1.6,.45,1), start .25s, 80ms stagger. Hanko lands in .7s from .65s, final -3°.
- Under 700px, big type clamp(44px,13vw,64px), mid clamp(22px,6.6vw,30px); omit small lines. Keep meaningful branding as DOM text with one H1.

The essential recognition cues are two lobes, the dip where their outlines meet, a pale curved cleft, red crown, cream low cheek, slightly flat seat, and heavy stippled grain. Changing these into generic shaded circles loses the subject even if the palette is similar.

### Pixel-built sprite

Build into ImageData once, then cache. Normalized coordinates use radius 1 and y down. `smooth(a,b,x)` is clamped smoothstep and supports reversed endpoints; `mix(a,b,t)=a+(b-a)t`.

```js
const RAMP = [
  [0.00,[160,8,24]], [0.20,[212,42,60]], [0.40,[235,96,108]],
  [0.60,[246,150,150]], [0.78,[250,196,172]],
  [0.90,[252,228,178]], [1.00,[254,242,198]]
];
const VARIETIES = [
  {hx:.26,hy:.46,spread:.26,glow:.32,bias:0},
  {hx:.14,hy:.52,spread:.22,glow:.28,bias:-.04},
  {hx:.32,hy:.40,spread:.32,glow:.36,bias:.03}
];
// Front: tilted oval. Back: circle, showing as a left/top crescent.
const dx=nx-.2, dy=ny-.06, c=Math.cos(.32), s=Math.sin(.32);
const u=dx*c+dy*s, w=-dx*s+dy*c;
const qF=Math.hypot(u/.8,w/.92);
const qB=Math.hypot(nx+.1,ny+.1)/.87;
const kb=.03+.4*smooth(-.5,.7,ny);
const hb=clamp(.5+.5*(qB-qF)/kb,0,1);
let q=mix(qB,qF,hb)-kb*hb*(1-hb);
const qBase=(ny+.02*nx)/.88;
const hf=clamp(.5+.5*(qBase-q)/.2,0,1);
q=mix(q,qBase,hf)+.2*hf*(1-hf);
// Skip outside 1.07. Speckled coverage gives a thin fuzzy edge, not a halo.
const a=smooth(1.07,1-.07*.6,q);
const alpha=(Math.random()<a ? .82 : 0)+a*.18;

let t=.04+.6*smooth(-.7,.7,ny);
t+=V.glow*Math.exp(-((nx-V.hx)**2+(ny-V.hy)**2)/V.spread)+V.bias;
t-=.38*Math.exp(-((nx-.22)**2/.09+(ny+.78)**2/.05));
t-=.14*smooth(-.15,-.85,ny);
if(qF<1){
  const over=smooth(1.04,.92,qB)*(1-smooth(.25,.78,ny));
  const rim=smooth(.8,.995,qF)*over;
  t=mix(t,.6+.2*smooth(-.4,.8,ny),rim*.8);
}else{
  t-=(.06+.16*smooth(1.12,1,qF))*(1-smooth(.3,.8,ny));
}
const rimO=smooth(.8,1,q)*.62;
t=mix(t,.42+.42*smooth(-.5,.6,ny),rimO);
t+=(Math.random()-.5)*.32;
// Interpolate/clamp RAMP(t), then add shared RGB noise ±9; alpha *= 255.
```

Skip pixels with q>1.07 before writing. Stable per-sprite random sampling is sufficient; never rerun it during animation. Radius in buffer pixels is display radius×sres, with `sres=clamp(.8/(1+blur*.18),.3,.8)`. This intentionally coarse sampling makes the grain print-like. Pad by display radius×.27+blur×2.6, converting lengths consistently to buffer pixels.

Blur with a handwritten three-pass box blur on premultiplied RGBA, with effective box radius approximately blur; restore straight alpha afterward. This recipe requires no `ctx.filter`. Cache by row, variety, and quantized blur; quantize to .5px below 3px and whole pixels above. Invalidate on changed scale, resolution, or material. Build sprites and shadow before starting the intro.

### Projection and focus

World x spans the table, z goes away from the viewer, h is height above it. Row 0 is nearest. Set R=.53 cells, focusZ=2, D0=2.6:

```text
sFocus = W/6.2 desktop, W/3.3 mobile
F = sFocus*(2+D0)
s(z) = F/(z+D0)
gap = .85*2R*s(0)
camH = gap/(s(0)-s(1))
focusCY = .43H desktop, .46H mobile
horizon = focusCY+.9R*sFocus-camH*sFocus
screenX = W/2+x*s(z)
screenY = horizon+camH*s(z)-h*s(z)
```

Add rows until one is wholly above the viewport, at most 18. Use enough columns for the far row: half=ceil((W/2)/s(last)+1), cols=2half+1. Alternate a half-cell stagger, add ±.025 cell x/z jitter, cull fully side/bottom-offscreen fruit. Preserve distant rows; reducing the field to a few large rows destroys perspective. Keep base rotation within ±.11 rad, mirror about 25%, choose a variety.

Depth blur:

```text
dofK = (mobile?10:16)*(s(0)/350)
depth(z) = min(.75*dofK,
  dofK*abs(1/(2+D0)-1/(z+D0))/abs(1/(2+D0)-1/D0))
sx = abs(x*s(z))/W
edge = dofK*.7*smooth(.22,.56,sx)
blur = hypot(depth(row),edge)
```

Only the middle few fruit in the focus row are crisp. Side softness is lens falloff, separate from distance blur.

### Contact, entrance, and interaction

Seat each sprite by drawing at its contact point and lifting its center .9R·s. Cache a shadow with radial alpha .55 at center, .25 halfway, zero at edge, color (120,60,40), width 2.3R·s and height .34 of width. Squash widens it; height shrinks/fades it. Draw all shadows first, then fruit back-to-front.

Start each fruit above frame with zero vertical speed at height `(groundY+2.6*R*s)/s+random*.14`. Gravity is 34 cells/s². Entrance batches must be short enough that all visible first landings occur about 1–1.6s after caches are ready:

```js
function entranceDelay(row,x,rows){
  const nearRows=4;
  const distantBatches=Math.ceil(Math.max(0,rows-nearRows)/3);
  const batch=Math.floor((rows-1-row)/3);
  const start=row>=nearRows
    ? .08+batch*.09
    : .08+distantBatches*.09+(nearRows-1-row)*.14;
  return start+Math.min(Math.abs(x),4)*(row>=nearRows?.006:.012)
    +Math.random()*.012;
}
```

Fade fruit and shadow over .16s after start; keep an actual fall. For upward-positive v, falling stretch is clamp(-v*.006,0,.12). On impact add impact*.075 to squash velocity, kick wobble, bounce once with restitution .28 if impact>3, then rest.

Springs: `sqv+=(-320*sq-9*sqv)*dt`, sq bounded [-.32,.36]; `wobv+=(-200*wob-7*wobv)*dt`, wob bounded ±.5. Integrate positions each substep. Draw at contact, rotate wob*.35, scale `(1+.75sq-.6fall,1-sq+fall)`, lift .9R·s, rotate rot0+wob*.6, mirror, then sprite.

Hover hit tests nearest rows first. A landed resting fruit hops with v=6.5, sqv-=4.2, wobv±=7; cooldown .32s. Neighbors within 1.3 cells get a scaled impulse .32/d after .06+d*.05s; exclude the source and guard zero distance. Click or Space/Enter uses a 1.5× hop ignoring cooldown. Arrow keys choose nearby fruit; show a discreet ring only during keyboard selection.

Cap elapsed dt at .1s and substep at ≤8ms. Sleep when fruit, springs, and pending ripples settle. Reduced motion starts seated, uses only gentle squash/wobble, and skips type motion. Debounce resize 120ms; rebuild projection/caches, regenerate entities only if row/column counts change. Discard hidden-tab elapsed time.

**Inspect:** lobed silhouette, pale cleft, red/cream distribution, coarse stable grain, crisp center versus blurred edges, seated fruit, intact distant perspective, real first falls, one bounce, local ripple, no idle rendering after settling.

## 2. Carrier bag: a coupled deforming system

### Scene and supporting design

Source palette: pink #cf3a45, ink #2b2a28, Inter Tight display and Inter UI. A restrained PÊCHE logo top-left balances a bottom-left two-line “From orchard / to table.” headline and reserve button; a small dish card sits bottom-right. Nothing is needed top-right. The central bag remains the focal object.

The source delivery is one self-contained HTML file, vanilla JS, a stage canvas plus an offscreen fruit layer, no libraries, and only Google Fonts/the specified dish photo as external resources. Individual fruit sprite caches are generated locally. These constraints belong to this source brief; they are not a ban on a host project's established stack.

The pink mesh uses five radial gradients, each transparent by 70%, over #f7d3d6: #ffd9e1 at 8% 12% (55%×60%), #f6b3c3 at 92% 8% (50%×55%), #fde6e8 at 50% 48% (60%×60%), #f3a9ba at 12% 92% (55%×60%), #ffc6c4 at 90% 88% (60%×65%). Add a generated warm 220px grain tile, ~40% coverage, multiply .32; a 3px white dot screen uses .6px dots fading by 1.1px, soft-light .2.

On desktop, headline max-width min(760px,50vw), clamp(50px,7vw,115px), .94 line-height, -.035em tracking; CTA is in the same block, 24px below. Word entrances rise 20px with 70ms stagger. On narrow/portrait screens put the bag above the title and stack the card below. Refit after fonts load. Do not squeeze the bag into title space using assumptions about unloaded font metrics.

The source dish image is explicitly remote: `https://pub-711c6e209da84280a051d7c71b64359e.r2.dev/peach/peach-dish.jpg`. If reused, provide alt “Sliced white peaches with raspberries, honey and pink peppercorns”, a pink radial fallback (#f6c9c4 to #e9a9a6 with faint #fbe3d6 highlight), and hide the img on error. Crop inside an overflow-hidden image box, scale 1.5 from 34% 32%. Card width 300px, radius 20px, padding 8px, image 176px; on mobile use full width and 118px height. Place white text over a dark lower gradient. Hover lifts 4px, scale 1.015, image 1.58, arrow +5px.

Optional source pixel cursors use outlined pink/white ASCII bitmaps converted to data URLs: arrow at ~4px/pixel, hand ~4.6px/pixel. Round pixel boundaries in device pixels so fractional scaling stays crisp; scale hotspots consistently. Keep native fallbacks, and scope replacement to the designed demo. This is a visual treatment, not a prerequisite for bag physics.

### Units and fruit sprites

One unit is viewport height/1000; all local positions use y down. Desktop scale sc=min(1.27,viewportWidthInUnits/1008), cluster horizontally centered with CY=500-47sc. Mobile sc=min(1.03,Wu/600,(titleTop-90)/600), fit to the actual available space above the title; guard nonpositive space with a usable smaller/static layout.

Fruit data `(x,y,r,rot,palette)`:

```text
(-95,-40,128,-.35,0), (104,-118,86,.55,1),
(146,84,132,2.2,2), (-62,226,130,-2.3,3), (-178,-196,58,1.1,4)
drop order: 3,2,0,1,4
palettes, core / mid / edge / rim:
#d8102c #f0344a #ff7f96 #ffd0dc
#ff1f6e #ff4a6a #ff8aa6 #ffd6e2
#e3123f #fb3f63 #ff90a8 #ffd8e2
#cc0d27 #ee2f45 #ff7a92 #ffcfdb
#f21d5c #ff4f75 #ff98b0 #ffdbe5
```

Pre-render each sprite once per resize. Unlike the two-lobe field fruit, these read as full softly shaded fuzzy spheres:

1. Radial disc core→mid .5→edge .84→rim 1; gradient center (+.22r,-.28r), inner radius .035r.
2. Clipped cheek at (-.57r,-.17r), radius 1.06r: pale pink alpha .62→.24 at .45→0.
3. Whole-sprite blur .085r; use a supported filter or downsample/upsample fallback for this recipe.
4. Diffuse grey-green dimple near (+.035r,-.77r), radius .21r, scale (.8,1.1), blur .045r; avoid a hard stem graphic.
5. Delicate suture rgba(160,20,60,.19), width .043r, blur .027r, from (.1r,-.7r) through (.1r,-.25r),(.34r,.15r) to (.3r,.64r).
6. Edge alpha scatter ±(a(1-a)4)*.55, small body alpha noise, color noise ±13, faint screen sin(x*1.25)sin(y*1.25)*5.

Use a stage plus an offscreen fruit compositing layer. Bag panel order: milky back rgba(255,252,251,.6), fruit in landing order, milky front rgba(255,250,248,.22). Use fills with no strokes. The open mouth omits the front wash so fruit there shows full color.

### Continuous bag outline

Fixed mouth L=(-212,-262), R=(210,-262), sag=(2,-240), sway pivot=(18,-900), sweep center=(0,20).

Handle control lists run top-to-mouth:

```text
Left outer: (1,-700),(-62,-580),(-135,-440), then L
Left inner: (18,-700),(-33,-580),(-92,-440),(-154,-262)
Right outer: (46,-700),(96,-580),(153,-440), then R
Right inner: (26,-700),(67,-580),(110,-440),(155,-262)
Front-panel return from R:
(210,-262),(153,-440),(96,-580),(46,-700),(26,-700),
(67,-580),(110,-440),(128,-300),(130,-190),(96,-96),
(-10,-58),(-120,-86),(-146,-200),(-128,-330),(-95,-460),
(-33,-580),(18,-700),(1,-700),(-62,-580),(-135,-440),(-212,-262)
```

Sweep 72 rays between the mouth corners through the bottom. The empty silhouette is a soft squircle (exponent 2.15, a=196, b=272+16fill). For each ray, compare the limp radius with the farthest intersection of any included fruit circle, radius `(r+26)*inclusion`. Ease into the fixed mouth corners over the first/last 22% so shoulders connect smoothly.

Crinkle radius by `1+.012sin(6φ+1.3)+.007sin(11φ+.4)`, then smooth radii with 14 passes of [1,4,6,4,1]/16. This distributes local fruit pressure into stretched plastic. Trim four body samples at each end so straps flow into shoulders. Assemble a full outer outline using handles and mouth sag; assemble a front outline using the front-panel return. Apply three Chaikin rounds, then closed Catmull-Rom-style Béziers with tension .36. A convex hull or unsmoothed circle union loses the limp bag and soft pressure distribution.

Transform bag-local points by squash `(1+.55s,1-s)`, add dy, then rotate th about the handle pivot. Keep fruit placement consistent with bag motion, adding relative spring offsets to express lag.

### Coupled physics and pointer input

Use fixed 1/240s steps, cap wall dt .05s. Bag starts dy=-150, th=.035, fades with smoothstep over .9s. Initial drop damping 13 for 1.4s, then 8.5. Steady springs: rotation k18/c1.5 targeting `.006sin(.8t)+.002sin(1.9t)`; drop k150/c8.5; squash k240/c9.

Drop at .75+.36×order seconds from just above viewport: y=-r*sc-40 in stage coordinates, target x±15, vy=300, tilt±.45. Gravity 4200 units/s²; ease sideways to target. Falling q=-min(.14,vy*.00005). After crossing the mouth, inclusion targets .35; after landing it springs to 1 (k170/c11).

Impact=vy. Fruit offset y velocity gains .13impact, random x kick, squash velocity .0012impact, spin kick, inclusion velocity +9. Bag receives mass m=r/130: dyv+=.035impact*m, sv+=.00028impact*m, and a side-dependent tipping impulse. Nearby landed fruit within 420 units receives outward/downward impulses and small squash. Fruit offset k130/c7, squash k300/c11, spin k60/c5. Scale fruit `(1+.8q,1-q)`; rotation=rest+bag+spin+.002ox. Feed bag rotational/vertical acceleration into fruit offset velocity to create inertia.

Hit-test the deformed hull in the same coordinate space used for drawing. Brush velocity is smoothed/capped ±3000; sway impulse is -.00003×horizontal velocity; jiggle nearby fruit by closeness and speed. On grab capture the pointer, sv+=.9, fruit qv+=1.4 and ovy+=40. Drag targets th=-tanh(dx/520)*.06 and dy=tanh(dyPointer/380)*34. On release/cancel unwind capture/state, sv-=.6 and fruit qv-=1.

Reduced motion starts full, seated, visible, without breeze/drop motion. Resize recalculates scale and sprites, including after fonts resolve. Intentional idle breeze is visible-only; hide/pause work with the tab or scene. Pointer decoration must preserve access to real controls.

**Inspect:** fruit-before-wash compositing, true-color mouth, continuous rounded bag shoulders, no outline strokes, bottom-first filling, bulges caused by arriving fruit, shared response with local lag, stable scaling after font load, and clean release on pointer cancellation.
