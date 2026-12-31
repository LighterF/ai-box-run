# Imported design skills

Imported on 2026-12-13 from the upstream repositories below. Skills are vendored so this repo works offline; update by re-copying the upstream folders and bumping the commit in this file.

| Skill(s) | Directory | Upstream | Commit | License |
| --- | --- | --- | --- | --- |
| Taste Skill (`design-taste-frontend` 2.5.1) | `design-taste-frontend/` | https://github.com/Leonxlnx/taste-skill | `952435f` | MIT |
| Emil Kowalski skills (22 skills, including `emil-design-eng`, `animate`, `review-animations`) | `animate/`, `animate-expo/`, ... `write-swift/` | https://github.com/emilkowalski/skills | `8660ace` | MIT |
| Impeccable (`impeccable` 4.13.8) | `impeccable/` | https://github.com/pbakaus/impeccable | `6a5c946` | Apache-2.0 |

## Local changes

- `design-taste-frontend/SKILL.md`: removed the Claude Code `hooks.Stop` frontmatter block; the gate is still runnable with `node scripts/gate.mjs`.
- `impeccable/`: paths rewritten from `.claude/skills/impeccable` to `.opencode/skills/impeccable` so commands in `SKILL.md` and `reference/` resolve here.
- License texts are kept next to each imported skill (`LICENSE`).

## Requirements

- Taste Skill: Node 22+ and Chrome/Edge/Chromium; `ffmpeg` optional.
- Impeccable: its launcher downloads the pinned engine binary on first use (see `impeccable/scripts/impeccable`); Node is not required at runtime.
- Emil skills: Markdown only.
