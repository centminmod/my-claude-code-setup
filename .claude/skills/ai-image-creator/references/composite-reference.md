# Composite banners

Places an existing logo and text on a solid or gradient background at any number of sizes. Offline and free; needs ImageMagick 7. It cannot use a picture as the background: for that, generate the art with `generate-image.py` and overlay the logo with `magick` directly.

## Workflow

1. You need the logo file, brand name, tagline and brand colors. Ask only for what is missing and matters; pick sensible hex values for named colors. No logo yet: generate one first.
2. `uv run --no-cache --no-project python "${CLAUDE_SKILL_DIR}/scripts/composite-banners.py" --init` writes a complete `banner-config.json`; edit it.
3. `--validate` before rendering: it catches font and logo problems.
   Rendering runs the same checks and stops on an error.
4. Render with `-c banner-config.json -o ./banners/ --json`. Use `--name NAME` to iterate on one. For more than about 6 sizes show the user a wide, a square and a tall one first. `--format webp` or `jpeg` if needed.
5. Look at one result of each layout. Dark lettering in the logo vanishes on a dark background, and a logo that already contains the name shows it twice: in both cases use only the mark (`"mode": "extract"`) and say so. A light fringe around the logo: raise `fuzz` to 30-45%.

To change colors or add sizes, edit the config and render everything again.

## Config

**logo**
- `path`: relative to the config file.
- `mode`: `full`, or `extract` with `crop` `{x, y, w, h}` in pixels to use only the mark from a larger image.
- `background`: `white` removes a white background (`fuzz`, default `15%`), `transparent` for a logo with alpha, `none` to use it as is.
- `aspect_ratio`: `[w, h]`, or `null` to detect it.

**brand**
- `title` (required), `tagline`, `url_text` (`null` hides it).
- `title_color`, `tagline_color`, `url_color`: hex.
- `background`: `{"start": "#hex", "end": "#hex"}` or `{"color": "#hex"}`.

**fonts:** `title`, `tagline` and `url` are lists tried in order; use font names or absolute paths to font files. No match for `title` or `tagline` is an error. The starter lists cover macOS and Linux.

**banners[]**
- Standard size: `{"preset": "iab-leaderboard"}` is enough. Any key below overrides the preset; `name` defaults to the preset's name. `--list-presets` prints them all (ads, social, web).
- Own size: `name` (unique, becomes the file name), `width`, `height`, `category`.
- `layout`: `horizontal` (logo left, text right; wide banners), `horizontal-compact` (one line; 728x90, 320x50), `centered` (logo above text; square and tall).
- `logo_height_pct`, `title_size_pct`, `tagline_size_pct`, `url_size_pct`: percent of banner height. Without `tagline_size_pct` or `url_size_pct` that line is left out; `--validate` warns about a missing tagline.
