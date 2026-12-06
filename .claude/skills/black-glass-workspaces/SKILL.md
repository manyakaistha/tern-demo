---
name: black-glass-workspaces
description: Design clear, preview-first creative and technical workspaces using near-black glass, tactile silver controls, restrained status accents, and compact progressive disclosure. Use when applying this dark studio aesthetic or reclaiming working space within it; preserve other established brands unless a restyle is requested.
---

# Black Glass Workspaces

Build a quiet instrument around the user's work. The reference language comes from Star Aligner: near-black surroundings, layered charcoal glass, thin silver edges, pill toolbars, precise sans-serif labels, and semantic cyan/amber/green accents. The image, canvas, timeline, or document remains the visual center.

Read [references/design-language.md](references/design-language.md) for material, layout, and interaction decisions. Adapt [assets/black-glass.css](assets/black-glass.css) into the project's styling system; it is a scoped material starter, not a layout template. These instructions are framework- and agent-independent.

## Design around the work

- Inventory existing controls and states before rearranging them. Map each to a visible control, disclosure, or clearly labeled alternate view. Preserve its state and behavior when panels collapse or move.
- Measure the usable viewport in CSS pixels, including operating-system scaling and application chrome. A monitor's physical diagonal and aspect ratio do not determine available space. Check both 16:9 and 16:10, including a 1280 × 720 or similarly constrained window.
- Give the central work surface the remaining width and height. Start with one compact app bar, a bounded inspector, an optional compact filmstrip, and a one-line activity summary. Remove repeated titles and redundant workflow/status rows before shrinking the controls or the image.
- Keep the primary action reachable while settings scroll. Use collapsible groups for secondary settings, and a reversible focus mode for inspecting the work. Show a persistent route back to setup.
- Treat optional panels as a space budget. Processing details expand on request; a running job should not automatically take the image's height. Hide or collapse inactive filmstrips, legends, or reference tools when an alternate preview makes them irrelevant, while retaining an explicit route back.
- Fit an image when it loads or the working area changes; preserve deliberate user zoom/pan. Distinguish Fit from 100%. Avoid an arbitrary low default zoom that leaves a tiny image inside a large canvas.

## Apply the language

- Establish the black environment, charcoal surface hierarchy, silver edges, and tactile selected controls together. Blur alone does not create the material.
- Use shallow nesting. Major shells have generous corners; fields and disclosures have smaller corners; compact tool groups and switches use capsules. Avoid a separate elevated card for every label.
- Keep imagery accurate: no decorative blur, tint, glass, opacity reduction, or gradients over scientific or creative pixels. Render chrome outside the image or as removable overlays.
- Use sentence case, short action labels, and tabular numerals for measurements. Color communicates a role, not decoration; accompany it with text or shape. Readable muted text must remain readable against its actual surface.
- Make selected, disabled, loading, error, and focus states distinct. Give icon buttons accessible names and tooltips. Native inputs and disclosures are preferred when they preserve the desired interaction.

## Show real work in progress

When a process can expose intermediate results, display actual partial output with its stage and completed count. Throttle previews independently of computation and avoid blocking the processing loop with full-resolution encoding. Keep the last valid image until its replacement loads. Explain preparation stages honestly; do not invent trails, measurements, progress, or estimated time.

Make preview failure recoverable without failing the underlying job. Cancel, retry, changing inputs, and completed results must not show stale output from a different run. Preserve original export quality separately from display previews.

## Verify

Inspect the running application at wide, scaled-laptop, narrow, and short sizes. Measure the work surface before and after; do not claim more usable space from mockups alone. Exercise the controls moved behind disclosures, focus-mode restoration, keyboard focus, zoom/fit, long paths, running/completed/failed states, and export. Confirm readable focus/contrast, reduced-motion behavior, solid fallback surfaces, and no trapped or overlapping scroll areas. Clearly distinguish presentation fixtures from a real processing run.
