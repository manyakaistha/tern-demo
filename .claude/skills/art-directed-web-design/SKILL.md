---
name: art-directed-web-design
description: Design and implement expressive websites, editorial layouts, and reusable visual interactions with distinctive typography, convincing materials, and precise motion. Use for creative landing pages, product experiences, menus, galleries, and bespoke pointer or scroll effects, including translating visual references into working interfaces. Preserve the existing brand and stack when integrating. Not intended for routine backend work or ordinary UI fixes without a visual design task.
---

# Art-Directed Web Design

Build a coherent visual idea whose composition, material, and behavior agree. The result should look intentional in a still image, feel understandable in motion, and remain useful when the effect is unavailable.

This skill distills ten reference briefs: a peach orchard hero, a deforming bag of fruit, a glass-cube trail, a circular page, a scroll-scrubbed chair, an editorial carousel, a hinged footer reveal, a preview menu, a staged number loader, and scattered link typography. Their transferable lesson is **specific visual intent translated into geometry, state, and observable behavior**. Their palettes, motifs, and numbers are optional recipe defaults, except when the current user explicitly requests them.

## Establish the design contract

Read the actual project and brief before choosing a treatment. Identify:

- **Purpose and scope:** what the visitor should understand or do; standalone experiment, full page, or integration into an existing design.
- **Visual hierarchy:** the focal object or phrase, supporting content, negative space, typography, palette, and material cues.
- **Behavior:** what starts the effect, what input controls, what stays fixed, and what happens on stop, reversal, leave, and interruption.
- **Constraints:** stack, deliverable format, asset availability, external-resource permissions, responsive requirements, and explicit prohibitions.
- **Acceptance evidence:** the few visual and behavioral observations that would demonstrate a faithful result.

Keep this contract brief; when implementation is requested, use it to implement rather than replacing the work with a plan. If the request is for a critique, design direction, or builder brief, deliver that artifact. Proceed on reversible art-direction choices when the brief leaves room. Ask only when an unresolved choice would change the intended outcome. Preserve supplied copy, destinations, assets, integrations, and precise requirements. Resolve contradictory requirements openly rather than silently approximating the defining effect.

For an open brief, choose a concrete direction: “an oversized indigo title beside a close-cropped copper vessel, with a slow metallic hinge reveal” is actionable. “Modern, premium, and interactive” leaves the important decisions unmade. Read [design judgment](references/design-judgment.md) for translating a mood into composition and judging visual quality.

## Design the still state first

Make the resting composition work at a desktop size and a narrow or short viewport. Establish proportions, readable hierarchy, image crops, baselines, and useful content before embellishment.

- Give the page a primary visual idea and let secondary details support it. Empty space is part of the composition.
- Choose type for its shape, weight, language support, and role. Size it against available space; verify the actual loaded font. Huge type still needs deliberate tracking, line breaks, and a responsive fit.
- Tie material to evidence: glass needs translucent faces and edge light; fuzzy fruit needs broken edges and tonal grain; stretched plastic needs a continuous softened silhouette; physical depth needs projection, occlusion, and contact.
- Use bounded variation to make repeated organic objects feel natural. Keep identity stable across frames. Deterministic poses suit repeatable type effects; randomized initial fruit variation can suit an organic scene.
- Keep backgrounds and texture subordinate to the subject and text. Do not add grain, grids, glows, cards, or novelty cursors unless they serve this direction.

Preserve the host page when adding a component. Full-screen clipping, cursor replacement, black backgrounds, oversized wordmarks, and scroll locking belong only to the contexts that request them.

## Define motion as an input contract

Choose the motion model that matches the visitor's expectation:

| Intent | Model | At rest or interruption |
| --- | --- | --- |
| Reveal content once | Explicit timeline or ordered states | Complete cleanly; closing can interrupt opening |
| Communicate weight or elasticity | Bounded spring simulation | Settle; retain continuity when input changes |
| Scrub a view or door with scroll | Direct mapping from progress or logical distance | Stop exactly; reverse with scroll |
| Draw a trail | Bounded accepted-position history | Freeze until movement; clear on exit |
| Emphasize a link | Repeatable character poses | Hold while active; smoothly return on leave |
| Rearrange a circular gallery | Continuous logical index plus a spring target | Wrap invisibly; announce selection when settled |

Separate layout, placement, rotation, reveal, and hover transforms into layers or explicitly composed transforms. Do not let independent effects overwrite each other. Keep hit areas stable while their visible children move. Use frame-rate-independent updates for simulations and followers, and no ongoing frame loop for an idle effect that should be still. Read [motion and runtime](references/motion-and-runtime.md) when implementing state, springs, coordinate systems, scheduling, or lifecycle behavior.

## Read only the relevant recipes

These references preserve the mechanisms and important calibration from the source briefs. Read a matching section when the task needs it; do not import unrelated effects or assume the recipe replaces the current brief.

| Task | Reference and sections |
| --- | --- |
| Procedural fruit, depth of field, impact springs, deformable plastic | [Material scenes](references/material-scenes.md): 1 peach field; 2 carrier bag |
| Holographic trail, preview navigation, staged loader, scattered lettering | [Pointer and typography](references/pointer-and-typography.md): 3 cube trail; 8 menu; 9 loader; 10 scatter |
| Circular native scrolling, asset-based spin, perspective gallery, hinged reveal | [Scroll and spatial systems](references/scroll-and-spatial.md): 4 circular page; 5 chair; 6 carousel; 7 door |

Use semantic HTML/CSS for typography and simple planar geometry; CSS 3D for real DOM faces and hinges; canvas for dense procedural sprites or a custom draw pipeline; transparent image sequences for exact product viewpoints. Follow the project's stack and the user's dependency constraints. Do not substitute a rotating flat image for changing 3D viewpoints or a generic gradient circle for a specifically modeled material.

## Build the whole usable experience

Keep editable content and tuning values in a coherent configuration. Separate content, layout/projection, generated assets, simulation/input state, and rendering where complexity justifies it. A small effect does not need a framework of abstractions.

- Reserve media geometry; render a poster or useful static state immediately. Decode or cache expensive assets before rapid use. Rebuild layout-dependent resources after meaningful resize or font changes without restarting the visitor's experience.
- Generate expensive pixels, noise, blur, masks, and sample geometry during setup or a cache rebuild. Reuse bounded pools or histories. Keep asset generation out of the hot path.
- Use local assets when required. Keep a supplied remote resource and its fallback when the brief explicitly calls for one. Do not assume a source demo, original ZIP, external generation service, or attachment exists.
- If a generation tool or required asset is unavailable, finish independent work and state the precise dependency. Provide an honest fallback if useful; do not claim a placeholder is the requested finished asset.
- Keep meaningful text and controls in the DOM. Give split letters one complete accessible label, keep decoration out of the tab order, and provide keyboard equivalents for meaningful custom interaction.
- Preserve native touch and vertical scrolling. Disable decorative pointer tracking for touch-only devices. Cursor effects should not block links or hide the cursor outside their intended area.
- Treat reduced motion as a designed state: static fruit or product poster, direct carousel selection, an immediately usable menu, and a finite page. Preserve the task and visual hierarchy.
- Handle loading failures, pointer cancellation, hidden tabs, offscreen media, and cleanup. A decorative loader must not trap access to ready content or misrepresent staged numbers as measured progress.

## Inspect, exercise, and refine

Use the available browser or preview tooling to inspect actual output when available. Check static frames for composition and real interactions for causality; neither alone is sufficient. Follow environment-specific browser instructions. If browser testing is unavailable, state that limit and distinguish code review from observed behavior.

Verify the relevant states: initial and settled view; active input; stopping; reversing; leaving or cancelling; rapid re-entry; resize; a narrow and a short screen; keyboard focus; reduced motion; and missing assets. For looping systems, check both boundaries and a stable DOM count. For physics, check recovery from interruption and that idle rendering stops when appropriate. Do not claim a test passed unless it was actually performed.

Review by consequence: a seam flash requires stable dimensions and preserved offsets; wobbling text requires a separate transform layer; cloudy glass needs face-level treatment; dull fruit needs the intended tonal structure before extra grain. Fix the largest visual mismatch first. Avoid unrelated polish and additional effects as a response to a weak composition.

Deliver the complete requested artifact, reusable component, or project change with required assets and editable settings. Briefly report what was built, how to use or tune it, what was verified, and any material limitation. Keep implementation rationale out of the visitor-facing design unless it helps the visitor act.
