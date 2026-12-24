# Prompting by category and platform

Contents: Category starting points · Text in images · Social and web sizes · Ad sizes · Print sizes

## Category starting points

Fill these in and add the background. Choose the model as in SKILL.md, not by category.

| Category | Include |
|---|---|
| Product photo | Surface material, product texture and finish, 85mm macro f/2.8, one soft key light with its direction, mood |
| Lifestyle | Real setting, two or three lived-in props, window light, 35mm f/2.8, human touch if wanted |
| Food | Garnish, steam or drips, surface, 100mm macro f/2.8, warm side light |
| Architecture | Materials, time of day, 24mm tilt-shift f/11, "corrected verticals" |
| Illustration, mascot | Named style, pose, palette, line weight, level of detail |
| Icon, logo | Flat shapes, at most 3 colors, solid background, "recognizable at 32px", no gradients or fine detail |
| Banner, ad | Subject in one third, clean empty area opposite for copy, a corner for the button, brand colors |
| Social post | One focal point, bold contrast, the platform's ratio |
| Infographic | Grid layout, every label and number spelled out in quotes (the user's, or from a source you can name; otherwise ask), one color per group |
| Print on demand | Isolated design, hard edges, few colors, solid #000000 or #FFFFFF background or `-t`; no gradients, shadows or noise at the edges |

Film stock names set a whole look: Portra 400 (warm, soft), Ektar 100 (saturated), CineStill 800T (tungsten, halation), HP5 (contrasty black and white).

## Text in images

For a poster or slide list every line in reading order, then add "Render exactly these lines, once each, and no other text." State hierarchy ("large headline above, smaller tagline below") and whether the text is part of the scene or overlaid. Describe the style: "bold condensed geometric sans-serif, ALL-CAPS", "ornate gothic blackletter", "rounded 70s display", "thin sans-serif, wide letter-spacing".

## Social and web sizes

| Target | Flags |
|---|---|
| Instagram or Facebook feed | `-a 4:5 -s 1K` |
| Story, Reels, TikTok | `-a 9:16 -s 1K` |
| Square post, LinkedIn | `-a 1:1 -s 1K` |
| Pinterest | `-a 2:3 -s 1K` |
| X post | `-a 16:9 -s 1K` |
| YouTube thumbnail, Facebook cover | `-a 16:9 -s 2K` |
| Open Graph 1200x630 | `-a 16:9 -s 1K`, crop; leave room for the overlaid title |
| Hero 1920x600, email header 600x200 | `-a 21:9 -s 2K`, crop |
| iOS icon 1024x1024 | `-a 1:1 -s 1K`; must be square, no transparency |
| Android icon, favicon, touch icon | `-a 1:1 -s 1K`, resize to 512, 32 and 16, 180; `-t` allowed on Android |
| Website logo | widest ratio that fits, then trim |

## Ad sizes

Generate the nearest ratio with high contrast, then crop to the exact pixels.

| Ad | Flags |
|---|---|
| Leaderboard 728x90, mobile banner 320x50 | `-a 8:1` (Gemini Flash family), else `4:1` (`muse`) |
| Billboard 970x250 | `-a 4:1` (Gemini Flash family, `muse`), else `21:9` |
| Rectangles 300x250, 336x280 | `-a 5:4` |
| Half page 300x600 | `-a 1:2` (`muse`), else `9:16` |
| Skyscraper 160x600 | `-a 1:4` (Gemini Flash family, `muse`), else `9:16` |
| Mobile interstitial 320x480 | `-a 2:3` |

## Print sizes

Use `-s 4K` (`muse` has one price for every size). That covers the mug wrap and the tote bag; upscale for the rest.

| Product | Pixels | Flags |
|---|---|---|
| T-shirt front or back | 4500x5400 | `-a 4:5`; say "3-4 inches below the neckline", not "center" |
| Mug wrap | 2700x1100 | `-a 21:9`; ask for seamless left-to-right tiling |
| Poster 18x24 / 24x36 in | 5400x7200 / 7200x10800 | `-a 3:4` / `-a 2:3` |
| Tote bag | 3600x3600 | `-a 1:1` |
| Phone case | varies | `-a 9:16`; keep the camera cutout clear |
| Sticker | varies | `-m gpt-flare -a 1:1 -t` without `-s`, then upscale; bold silhouette |

A full example prompt for each category: `references/prompt-categories.md` (read only the section you need).
