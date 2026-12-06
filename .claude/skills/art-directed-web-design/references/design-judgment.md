# Design judgment: turning a brief into a visual system

Read for open-ended art direction, composition, material choices, and visual review. Recipe numbers are useful calibration; the relationships explain why the designs work.

## What the ten examples teach together

| Example | Decisive visual idea | Behavior that reinforces it | Transferable judgment |
| --- | --- | --- | --- |
| Peach field | A camera looking across velvety fruit, framed by vertical crimson type | Gravity, contact, depth blur, and local hop ripples | Model material and optics together; preserve the distant rows that explain perspective |
| Carrier bag | Milky plastic stretched around distinct masses | Falling fruit deforms a shared hull and transfers inertia | Make interactions act on connected objects, with selective transparency explaining front/back |
| Glass cubes | Repeated luminous geometry becomes a ribbon | Sampled history freezes in place | A restrained fixed orientation can be the identity; additional spinning would obscure it |
| Circular page | A complete editorial composition returns to its opening | Native scrolling preserves residual position across invisible recentering | The seam is a designed spatial relationship, not just a scroll handler |
| Chair | A product isolated in calm space | Scroll selects actual changing viewpoints | Asset quality and consistent geometry are part of interaction quality |
| Luxury carousel | Bright central portrait with receding neighbors | Weighted drag, shared baseline, delayed outer cards | Perspective, screen-space gaps, and motion hierarchy create depth together |
| Footer door | A small physical surprise above an enormous still wordmark | A fixed hinge follows scroll reversibly | A small, specific gesture can carry a large composition |
| Preview menu | Oversized black links in broad white space | Ordered reveal, stable row hover, shared image preview | Choreography and pointer targeting must respect the same hierarchy |
| Number loader | Sparse white digits against hard black/blue changes | Discrete jumps and clipped horizontal character motion | Rhythm can come from a few deliberate events rather than constant motion |
| Scatter links | Flat typography with a controlled active disturbance | Repeatable poses hold while siblings dim | Expressiveness benefits from stable hit geometry and deterministic variation |

## Turn adjectives into decisions

For each important mood word, name an observable cue and a way to inspect it:

| Brief word | Observable decisions | Review question |
| --- | --- | --- |
| Editorial | Deliberate crop, a strong type scale, asymmetric balance, generous intervals | Does the eye move from focal content to supporting content in the intended order? |
| Tactile | Edge character, tonal structure, contact, deformation consistent with material | Would the object still read correctly without its label? |
| Luminous | Controlled transparent overlap, bright edges, a quiet background | Are edges legible, or has glow washed out the form? |
| Weighted | Small input lag, momentum proportional to gesture, limited overshoot, eventual rest | Does a gentle release settle differently from a fast flick? |
| Playful | Bounded displacement, a repeatable response, a clear return to rest | Does the object stay recognizable and easy to select? |
| Seamless | Equal dimensions, matching seam intervals, continuous logical state | Is the exact boundary indistinguishable from ordinary movement? |

Avoid accepting adjectives as a finished direction. Choose the composition and mechanics that make them visible. These associations are starting points, not fixed styles: luxury can also be bright and playful; a serious product can use organic materials.

## Compose through relationships

Decide which element carries identity, which explains the product, and which enables action. Give the dominant element room. Size and position supporting content relative to it: a restrained card can balance oversized type; a small video window can contrast with an immense wordmark. There is no requirement to use either arrangement in another brief.

Use anchors instead of unrelated pixel positions:

- Align a CTA with the headline's left edge and put it in the same flow block.
- Position an accent relative to a wordmark's width, not an arbitrary viewport coordinate.
- Anchor receding cards to one baseline and hinge, not to separate vertical centers.
- Fit a full-screen scene into the space that remains after actual title measurement on mobile.
- Include breathing room within the repeated page so the last section and next opening share the intended interval.

Check silhouettes and overlap as well as bounding boxes. A rectangle may fit numerically while a tilted door or scattered letter still creates overflow. Review the fully active state on a short viewport, not only the attractive desktop resting frame.

Responsive design can change the composition: move the bag above the title, stack a gallery, reduce a full product overlay, or tighten the carousel's side fades. Preserve the focal relationship and usable reading order instead of shrinking every desktop value by the same factor. Use the component's available space when embedded, rather than assuming the full viewport is available.

## Art-direct the assets as a set

Choose images for shared light, palette, crop, contrast, and subject scale. A red editorial carousel can alternate a silhouette, tailoring detail, flower, jewelry, perfume, fabric, and coat while still feeling like one collection. A set of unrelated attractive stock images will not necessarily form a coherent sequence. Check both the central full view and the receding cropped view.

For a product cutout, consistent geometry, alpha edges, padding, and viewpoint matter more than a spectacular single frame. For a small cursor preview, distinct large shapes and color fields should survive its final size. For an image with overlaid text, choose or crop a readable zone and reserve enough local shading; do not assume the photograph will cooperate.

Use supplied assets when available. If creating or sourcing assets is authorized, match the art direction and resource constraints, then save the needed local derivatives when the brief calls for them. Keep a useful fallback for failures. An asset that is unavailable or only approximately represented remains a stated limitation, not an invisible completed step.

## Typography is geometry

The font family, weight, spacing, line height, and line breaks determine the composition together. Inspect the real glyphs and loaded metrics. A wordmark must fit its available width without wrapping; `clamp()` alone does not prove it fits. Use container-aware sizing or measured fitting where needed, with reasonable lower bounds and a readable fallback.

Keep hierarchy intentional: display faces for large identity or editorial statements, quieter UI text for actions, and monospace only when its texture serves labels or contrast. Existing brand type usually takes precedence over recipe fonts.

Vertical Japanese typography needs suitable glyph coverage, vertical writing rules, and correct reading order. Character-split animation should preserve one coherent accessible heading or link name. Font subsetting is useful only when the glyph set is known; editable text must not lose missing characters.

For animated type, keep line boxes and hit areas stable. Put clipping on the reveal wrapper, free overflow on scatter effects, and hover displacement on a different layer from entrance motion. Changing opacity on a whole group can accidentally dim the selected link too; dim siblings individually.

Check text and focus contrast on the actual background, including media overlays and fallback images. With a prescribed palette, improve placement, local shading, or halos as appropriate to the brief. Texture and low-opacity editorial labels still need to be readable at their rendered size.

## Material begins with form

Work from the largest cues toward the smallest:

1. Silhouette and proportions.
2. Tonal structure, overlap, translucency, and light direction.
3. Contact with the environment and depth ordering.
4. Surface texture, grain, fuzz, screens, and small edge light.
5. Response to force or input.

A noisy sphere does not automatically become a peach. A peach's lobes, cleft, crown-to-cheek coloration, flattened seating, and speckled edge make it recognizable. Plastic needs a shared continuous outline softened across contact points, rather than a tight polygon following each fruit. Glass needs all six faces, lighter rear faces, and clear edges; reducing opacity on a flattened wrapper loses that geometry.

Texture belongs to a coordinate scale. Coarse sprite sampling can suggest stippled print; high-resolution noise may look like digital dust. Cache the intended texture so it does not regenerate into flicker. Screen grain should remain subordinate enough that text and content survive at the final display size.

Do not introduce physical realism that contradicts the direction. The cube ribbon has no ground shadow and does not rotate with movement. The chair is a cutout with a locked camera. A still, controlled effect can be more faithful than a more elaborate simulation.

## Choreography expresses hierarchy

Order entrances by visual logic rather than DOM order alone. Group small distant peaches so perspective arrives quickly, then let heavier near rows land individually. Fill a bag bottom-first so its changing outline has a cause. Let a menu surface arrive before its content. Let a closing menu remove content before withdrawing the surface.

Stagger is an interval and a total-duration decision. More repeated objects should not accidentally extend an entrance into a procession. Batch them, cap secondary delays, and keep important content available. Reduced motion should preserve the final layout without making the visitor wait through an invisible timeline.

For scroll effects, derive output from input rather than running an unrelated entrance. Stopping scroll should hold the door angle or chair frame. For spring effects, stopping input can allow a short, causally related settlement. Decide which behavior belongs to the design before choosing an animation API.

## Write a brief another builder can execute

When the requested deliverable is a design specification or prompt, translate the idea into observable relationships. Describe the composition and hierarchy, type and material, geometry and anchors, input-to-output behavior, interruption/idle states, responsive recomposition, editable content, fallback, and acceptance checks where relevant. State what must remain invariant and which values are suggested starting points. Do not require an exact low-level algorithm unless it carries the visual identity or solves a fragile constraint.

For example, “a glass cube follows the mouse” leaves orientation, history, fade, and stopping undefined. “Record positions 8px apart, retain 30 equally sized fixed-orientation cubes, fade by history age, freeze on stop, clear on exit” describes a buildable behavior. “Springy” becomes a bounded weighted release with a short settle; “seamless” becomes equal measured copy geometry and a residual-preserving correction. Match the amount of specification to the effect's complexity. A simple focus treatment does not need a simulation runbook.

## Review as a designer

Inspect a small number of meaningful frames: initial, settled, strongest active state, narrow viewport, and a boundary or interrupted state. Then exercise motion. Ask:

- **Hierarchy:** What is noticed first? Does that match the purpose? Is the CTA or next action legible?
- **Identity:** Which specific relationships distinguish this design? Would replacing the copy leave only an interchangeable template?
- **Coherence:** Do typography, crop, palette, edge treatment, and motion suggest the same world?
- **Fidelity:** Is the defining mechanism present, including the state where it is easiest to fake?
- **Restraint:** Is each texture, delay, and movement doing useful work? Can a weaker secondary effect be removed?
- **Fit:** Do loaded fonts, short screens, focus rings, active transforms, and fallbacks still fit?
- **Continuity:** Are input changes, wrap boundaries, media failures, and reduced motion deliberate states?

Fix the largest mismatch first. If the focal object is the wrong shape, tuning an easing curve will not rescue it. If the page is weak at rest, adding entrances will not supply hierarchy. If input feels wrong, a static screenshot cannot validate it.

## Transfer to an unfamiliar brief

For an archival ceramics store, the transferable process might produce warm paper, a dark sculptural serif title, a sharply lit vessel, and a small scroll-driven lid reveal. The relevant ideas are material cues, a strong still composition, a mechanically meaningful hinge, and a static fallback. Peaches, rainbow cubes, giant blue links, and a number loader would need their own justification.

For a restrained software pricing page, the same judgment may produce precise type, useful comparisons, a quiet focus response, and no theatrical effect at all. Apply the level of expression the task supports.
