"""contact-sheet: a grid of images with captions, e.g. render-preview's renders of a model library.

Each cell's caption: the text given after '::' (image.png::caption), else from the render's <image>.json (written by
render-preview: name, triangles, variant/primvars, license and author from the model's meta.json), else from a
meta.json beside the image, else the file name. --row starts a new row (a heading for it is optional: --row "LOD low").
"""

import argparse
import json
import os
import sys

from PIL import Image, ImageDraw, ImageFont


def font(size):
    for path in ("/System/Library/Fonts/Helvetica.ttc", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/TTF/DejaVuSans.ttf"):
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                pass
    return ImageFont.load_default()


def caption_of(image_path):
    """caption lines for an image: its render-preview json, else a meta.json beside it, else its name"""
    info = {}
    sidecar = os.path.splitext(image_path)[0] + ".json"
    beside = os.path.join(os.path.dirname(os.path.abspath(image_path)), "meta.json")
    for path in (sidecar, beside):
        if os.path.exists(path):
            try:
                info = json.load(open(path))
                break
            except (OSError, ValueError):
                pass
    name = info.get("name") or os.path.splitext(os.path.basename(image_path))[0]
    first = name
    if info.get("geometry_from"):
        first += f" ({info['geometry_from']})"
    if info.get("triangles"):
        first += f"  {info['triangles']:,} tris"
    lines = [first]
    choices = [f"{k}={v}" for k, v in (info.get("variants") or {}).items()]
    choices += [f"{k}={','.join(f'{c:g}' for c in v) if isinstance(v, list) else v}" for k, v in (info.get("primvars") or {}).items()]
    if choices:
        lines.append("  ".join(choices))
    credit = " ".join(str(info[k]) for k in ("license", "author") if info.get(k))
    if credit:
        lines.append(credit)
    elif info.get("title"):
        lines.append(str(info["title"]))
    return lines


def main():
    parser = argparse.ArgumentParser(prog="contact-sheet", description=__doc__.split("\n\n")[0])
    parser.add_argument("-o", "--out", required=True, help="output image (.jpg or .png)")
    parser.add_argument("items", nargs="*", help="images (image.png or image.png::caption); --row [heading] starts a row")
    parser.add_argument("--cols", type=int, default=0, help="cells per row when no --row is given (default: up to 6)")
    parser.add_argument("--cell", type=int, default=360, help="cell width in pixels (default 360; height keeps each image's aspect)")
    parser.add_argument("--title", help="a line across the top")
    # --row [heading] splits the images into rows: pulled out of argv before argparse sees it
    argv = sys.argv[1:]
    groups = [[None, []]]
    options = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--row":
            heading = None
            following = argv[index + 1] if index + 1 < len(argv) else None
            if following is not None and not following.startswith("-") and not os.path.exists(following.split("::")[0]):
                heading = following
                index += 1
            groups.append([heading, []])
        elif token in ("-o", "--out", "--cols", "--cell", "--title") and index + 1 < len(argv):
            options += [token, argv[index + 1]]
            index += 1
        elif token.startswith("-") and token != "-":
            options.append(token)
        else:
            groups[-1][1].append(token)
        index += 1
    args = parser.parse_args(options)
    groups = [g for g in groups if g[1] or g[0]]
    if not groups:
        parser.error("no images")
    if len(groups) == 1 and groups[0][0] is None:
        images = groups[0][1]
        cols = args.cols or min(6, len(images))
        groups = [[None, images[i:i + cols]] for i in range(0, len(images), cols)]
    headings = [g[0] for g in groups]
    rows = [g[1] for g in groups]

    text_font, small_font, title_font = font(16), font(13), font(20)
    cell = args.cell
    line = 18
    pad = 8
    cells = []
    for row in rows:
        built = []
        for item in row:
            path, _, given = item.partition("::")
            if not os.path.exists(path):
                print(f"contact-sheet: no such image: {path}", file=sys.stderr)
                return 1
            picture = Image.open(path).convert("RGB")
            picture = picture.resize((cell, max(1, round(picture.height * cell / picture.width))))
            built.append((picture, [given] if given else caption_of(path)))
        cells.append(built)
    columns = max((len(r) for r in cells), default=1)
    caption_height = pad + line * max((len(lines) for r in cells for _, lines in r), default=1)
    heights = [(max((p.height for p, _ in r), default=0) + caption_height + (line + pad if headings[i] else 0)) for i, r in enumerate(cells)]
    top = (28 + pad) if args.title else 0
    sheet = Image.new("RGB", (columns * cell + (columns + 1) * pad, top + sum(heights) + pad * (len(cells) + 1)), "white")
    draw = ImageDraw.Draw(sheet)
    if args.title:
        draw.text((pad, pad), args.title, fill="black", font=title_font)
    y = top + pad
    for row_index, row in enumerate(cells):
        if headings[row_index]:
            draw.text((pad, y), headings[row_index], fill="black", font=text_font)
            y += line + pad
        for col, (picture, lines) in enumerate(row):
            x = pad + col * (cell + pad)
            sheet.paste(picture, (x, y))
            for n, text in enumerate(lines):
                draw.text((x + 2, y + picture.height + 4 + n * line), text, fill="black" if n == 0 else (60, 60, 140), font=text_font if n == 0 else small_font)
        y += heights[row_index] - (line + pad if headings[row_index] else 0) + pad
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    sheet.save(args.out, quality=90)
    print(f"contact-sheet: wrote {args.out} ({sum(len(r) for r in cells)} images, {len(cells)} rows)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
