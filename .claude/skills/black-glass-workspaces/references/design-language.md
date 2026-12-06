# Material and workspace reference

## Visual hierarchy

The environment recedes; the work is clear; controls feel physically differentiated. Use a near-black page (`#050505`), a canvas surround around `#080808`, and inspector surfaces around `#111111`–`#1b1b1b`. Use white at roughly 10–16% opacity for ordinary boundaries and a slightly brighter top edge. Text is silver-white (`#ececee`), secondary text around `#aaaab2`, and explanatory text around `#919199`; verify actual composited contrast.

A shell combines a very shallow dark vertical gradient, a one-pixel border, a restrained inset highlight, and a soft contact shadow. Blur of 16–24px is optional where there is content behind chrome; opaque charcoal is the fallback. Large ambient neon glows, colored glass backgrounds, animated grain, and glossy overlays on imagery change this reference's character.

Use 18–24px outer corners, 10–12px fields, 8–10px nested groups, and fully rounded tool capsules. Keep spacing on a small 4px grid. Default dense desktop controls can be 32–36px tall; make primary actions and touch controls around 40–44px. Do not reduce every target to rescue a poor layout.

System sans-serif typography fits the instrumental tone: approximately 14px body, 12–13px supporting text, and 18–20px panel headings. Larger marketing headlines consume working space. Use monospaced or tabular numerals for coordinates, frame counts, percentages, and zoom; reserve uppercase for a few tiny section labels.

## Controls

The principal action uses a brushed silver fill and a dark label. A selected segment is raised slightly by its border and inset highlight; inactive segments merge into the surrounding capsule. Inputs are recessed near-black with a fine neutral boundary. Switch thumbs and slider handles share the silver treatment.

Use cyan for one active scientific reference and amber for another only when the domain needs that distinction. Green marks successful work, amber marks attention/cancellation, and red marks failure. A ring, icon, label, or count must communicate the same meaning without color. Keep the number of simultaneous accents low.

Hover can brighten a border or translate an actionable surface by 1px. Use roughly 120–180ms transitions. Avoid perpetual decorative motion. Honor reduced motion; retain strong boundaries under forced colors and without backdrop filtering.

## Space budget

Treat these as starting values, adapting to actual content:

- App bar: 48–56px, combining brand, sequence identity, navigation, and job status without repeated headings.
- Inspector: about 288–336px wide, with a single internal scroll area and a stable action footer. At smaller widths use a drawer or stack it below the work; preserve component state.
- Workspace: `minmax(0, 1fr)` in both grid directions. A compact toolbar precedes the flexible image. Use `min-width: 0` and `min-height: 0` through the flex/grid chain.
- Filmstrip: approximately 56–76px including its count; collapsible with an explicit restore control. Do not let empty thumbnails reserve an entire panel.
- Job summary: approximately 40–52px, with stage, percentage, progress, and a details toggle. Detailed diagnostics may scroll or open separately without unexpectedly resizing the image.

Prefer removing repeated titles, excess panel padding, duplicate statuses, and always-expanded diagnostics over removing functional controls. A fixed viewport layout needs a fallback for short windows and large text. At narrow widths allow natural page scrolling and wrap controls instead of hiding overflow.

## Preview lifecycle

Offer clearly named source, live, and result views only where relevant. A source frame retains reference tools; a live stack uses actual intermediate pixels and an honest label such as “Stacking · 24 / 120 frames.” Before a stack exists, keep the source visible and explain the current stage. On completion, retain a route to source and live views as appropriate to the product.

Fit the preview into its container using image dimensions and container measurements. Preserve aspect ratio and input coordinates. Only add controls appropriate to the active image; do not let clicking a live composite edit reference coordinates on a hidden source.

Use monotonic revisions or equivalent run-specific identities for live frames. Limit image size, encoding rate, memory, and request concurrency. Pause updates for inactive views if useful; cancellation and source changes invalidate old updates. Display conversion must never overwrite the export.

## Acceptance evidence

Compare image-region dimensions at equal viewport size and state, including a running job. Check at least a 1440 × 900 desktop, a 1280 × 720 scaled laptop, and a compact window; adapt dimensions to the actual target. A 1920 × 1200 panel at 150% scaling resembles a 1280 × 800 CSS viewport before app chrome.

Check one complete path from input to export, the accessibility of relocated settings, cancellation/error recovery, and restoring the inspector from focus mode. Document limits honestly: a fixture can validate layout and controls, but cannot establish that real intermediate processing data reaches the preview.
