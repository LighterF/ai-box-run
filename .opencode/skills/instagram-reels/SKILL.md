---
name: instagram-reels
description: Extract text and advice from public Instagram reels without an account (yt-dlp + ffmpeg + tesseract fas OCR), classify claims, build a semantic network, and produce Instagram-style HTML/PDF reports. Use for reel/post text extraction, content analysis, advice taxonomies and phone-first visual reports.
---
# Instagram reels → text → network → report

## 1. Download (public reels, no login)
`yt-dlp` works on public reels with no cookies. Always keep metadata.

```bash
yt-dlp --write-info-json -o "media/%(id)s.%(ext)s" "https://www.instagram.com/reel/<id>/"
```
- `duration` may be `None`; verify with `ffprobe -show_entries format=duration`.
- Metadata (`description`, `like_count`, `uploader_id`, `timestamp`) is more reliable than scraping the page.
- Respect personal/private content; do not archive logged-in-only media.

## 2. Frames + Persian OCR
```bash
ffmpeg -y -i in.mp4 -vf "fps=2,scale=1080:-2" frames/%03d.png
ffmpeg -y -i in.mp4 -vf "select='gt(scene,0.25)',scale=1080:-2" -vsync vfr frames/s_%03d.png
ffmpeg -y -i f.png -vf "format=gray,eq=contrast=1.6:brightness=0.05,unsharp=5:5:1.0" pre.png
tesseract pre.png stdout -l fas+eng --psm 6
```
- Deduplicate lines with a normalized key (`re.sub(r"\W","",line)`), not exact string equality.
- Normalize `ي→ی`, `ك→ک`, collapse spaces; drop lines with <2 Persian letters.
- OCR on animated decorative text is a **draft**: read key frames visually and correct the final quote by hand. Report that you did.

## 3. Typed claims (the operational layer)
Do not analyze raw OCR sentences. Convert each reel into atomic claims:

```json
{"id":"C1","text":"...","category":"رفتاری","theme":"دیده‌شدن","actionable":5,"explicit":4}
```
- Categories should match the user's taxonomy plus needed extras (e.g. mental / behavioral / appearance / sexual / timing).
- Themes are reusable labels (security, being seen, respect, mental load, initiative, maintenance…), defined once with a one-line definition.
- Add a lexicon tagger (`theme → keywords`) and audit it against curated claims; report recall (e.g. recall@3). This makes the pipeline reproducible instead of hand-wavy.
- Score: `0.45*(support/max) + 0.35*(actionable/5) + 0.20*(explicit/5)`. State that weights are a design choice.

## 4. Semantic network
- Bipartite graph: reel ↔ theme; node size = number of independent creators.
- Also compute theme co-occurrence per reel and a coverage heatmap.
- Do not claim consensus unless a theme crosses 50% of sources; "max 3 of 7" is a finding, not a failure.

## 5. Instagram-style report
- Phone page: 430×763 px = 114×202.6 mm (9:16). `dir="rtl"` for Persian.
- Structure: cover → method → 3 divider stories → 7 feed posts → taxonomy → network → consensus → appearance → score matrix → mechanism → principles → critical reading → build log → sources → back cover.
- Feed post anatomy: gradient-ring avatar, handle, media still, action icons, likes, **exact quote**, then an "extraction" card with category + theme + actionability meter.
- Palette: near-black `#07070B`, cream `#F7F3E8`, IG gradient `#FFD600→#FF7A00→#FF2D55→#D300C5→#7638FA`, gold `#F2C14E`.
- Embed fonts (Vazirmatn TTF/woff2) and images as base64 so the HTML is one file.
- Abstract gradient dividers look better than reused video frames with text; generate with PIL blobs + grain.

## 6. PDF gotchas (Chrome)
```bash
google-chrome --headless --no-sandbox --no-pdf-header-footer \
  --virtual-time-budget=8000 --print-to-pdf=out.pdf "file:///abs/report.html"
```
- **Extra pages:** `.page + .page{margin-top:10px}` has higher specificity than `@media print{.page{margin:0}}`. Override `.page,.page + .page{margin:0}` and keep page height a few px below `@page`.
- **Gradient text** (`background-clip:text`) can render as a colored rectangle in PDF. Use solid color for inline headings.
- **Mutating charts:** generate charts without baked titles; let HTML supply the title.
- **RTL bars:** `ax.invert_xaxis()` + `ax.yaxis.tick_right()` + value labels `ha="right"`.
- Check `pdfinfo | grep Pages` against expected sections, then `pdftoppm` and inspect every spread.

## 7. Delivery
- Keep code, `transcript.json`, `curated.json`, `network.json`, charts and the build log in `data/files/personal/instagram-reels/`.
- Copy final PDF/HTML + a small evidence zip to `outputs/` for Telegram; verify with `ok:true`.
- Write the experience file (`experience.md`) with what worked, what failed and the exact gotchas. This is part of the deliverable.
