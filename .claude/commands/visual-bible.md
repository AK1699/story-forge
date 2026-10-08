---
description: Derive the project's visual bible from the style preset and the story
---

Project directory: $ARGUMENTS

The visual bible is the rendering constitution for every image in this
project. It applies the configurable style preset — never hard-code a style —
and makes it specific to this story.

1. Read `context/style-preset.json`, `story/final.json`,
   `context/character-bible.json`, `context/object-bible.json` and
   `context/location-bible.json` in the project directory.
2. Derive the story-specific visual system: a named palette (concrete colours
   with usage notes, in the preset's palette direction), recurring visual
   motifs drawn from the story, and composition rules for the preset's aspect
   ratio.
3. Write `context/visual-bible.json` with exactly: `medium`, `rendering`,
   `palette` (array of ≥3 named colours with usage notes), `paper_texture`,
   `illustration_style`, `caption_typography`, `aspect_ratio`,
   `composition_rules` (array), `recurring_motifs` (array),
   `style_keywords` (array of ≥3 keywords every image prompt must include),
   `negative_keywords` (array — include the preset's `never` list),
   `source_preset` (the preset's `name`).
4. If the style preset contains a `direct_address` object (a fourth-wall
   directive — the subject looks down the lens and addresses the viewer), copy
   it through verbatim into the visual bible as `direct_address`, and fold its
   intent into `composition_rules` (eye-level, to-camera framing; subject
   isolated in shallow focus) and `style_keywords` (e.g. "direct eye contact
   with viewer", "looking into the lens"). Omit the field entirely for presets
   that do not declare it.

Output only the JSON file.
