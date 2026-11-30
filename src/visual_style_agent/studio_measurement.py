"""Cross-check studio background and portrait crop against the bound source image."""
from hashlib import sha256
from io import BytesIO
from itertools import groupby
from pathlib import Path
from statistics import median

from PIL import Image, ImageDraw, ImageStat

from .domain import AgentError


def _margin_levels(image, boxes):
    """Require consistent neutral patches on both sides, clear of people and overlays."""
    width, height = image.size
    radius = max(1, min(width, height) // 150)
    levels = []
    for x in (.04, .96):
        side = []
        for y in (.10, .35, .60, .85, .99):
            if any(box['x'] - radius/width <= x <= box['x'] + box['width'] + radius/width
                   and box['y'] - radius/height <= y <= box['y'] + box['height'] + radius/height
                   for box in boxes):
                continue
            cx, cy = int(x * width), int(y * height)
            patch = image.crop((cx-radius, cy-radius, cx+radius+1, min(height, cy+radius+1)))
            stats = ImageStat.Stat(patch)
            rgb = stats.median
            if min(rgb) < 170 or max(rgb) - min(rgb) > 10 or max(stats.stddev) > 5:
                return []
            side.append(round(median(rgb)))
        if len(side) < 3:
            return []
        levels.extend(side)
    return levels if max(levels) - min(levels) <= 18 else []


def _edge_run(image, person, labels, levels):
    """Find a dark run at the bottom edge connected to the person higher in the frame."""
    if person['y'] + person['height'] < .95 or person['height'] < .5:
        return 0
    left, right = person['x'], person['x'] + person['width']
    top = 1 - .08 * person['height']
    if any(box['y'] + box['height'] >= top and box['x'] < right and box['x'] + box['width'] > left
           for box in labels):
        return 0
    width, height = image.size
    grey = min(levels)
    # Exclude a footer/border underlying a portrait whose shoes nearly touch the frame.
    for x in (.04, .96):
        rgb = image.getpixel((int(x * width), height-1))
        if min(rgb) < grey - 22 or max(rgb) - min(rgb) > 10:
            return 0
    band = image.crop((int(left * width), int(top * height), min(width, round(right * width)), height)).convert('L')
    if not band.width:
        return 0
    # Resize horizontally only, so even a single clear row below a shoe is preserved.
    band = band.resize((min(192, band.width), band.height), Image.Resampling.BOX)
    mask = band.point(lambda value: 255 if value < grey - 22 else 0)
    edge = band.crop((0, band.height-1, band.width, band.height)).tobytes()
    longest = 0
    for dark, columns in groupby(enumerate(edge), lambda item: item[1] < grey - 55):
        if not dark:
            continue
        xs = [x for x, _ in columns]
        run = len(xs) / band.width * (right - left)
        if run < .02 or run <= longest:
            continue
        # Require both a high-contrast cut and connected foreground through the lower band.
        component = mask.copy()
        ImageDraw.floodfill(component, (xs[len(xs)//2], band.height-1), 128)
        if 128 in component.crop((0, 0, band.width, 1)).tobytes():
            longest = run
    return round(longest, 4)


def studio_measurement(layout, asset):
    """Return the effective layout and evidence for any change, preserving the input."""
    background = layout.get('background_kind')
    if (background not in ('pure_white', 'light_solid') or layout['role'] not in ('hero', 'worn')
            or layout.get('light_kind') not in ('studio_soft', 'studio_hard')
            or len(layout['people']) != 1 or (background == 'light_solid' and layout['crop'] != 'full_body')):
        return layout, None
    raw = Path(asset['path']).read_bytes()
    if sha256(raw).hexdigest() != asset['sha256']:
        raise AgentError('棚拍测量的原图哈希不符')
    with Image.open(BytesIO(raw)) as source:
        if min(source.size) < 100 or 'transparency' in source.info:
            return layout, None
        if 'A' in source.getbands() and source.getchannel('A').getextrema()[0] < 255:
            return layout, None
        image = source.convert('RGB')
    person = layout['people'][0]['box']
    labels = [label['box'] for label in layout['labels']]
    levels = _margin_levels(image, [person, *labels])
    if not levels:
        return layout, None
    changes = {}
    # Preserve near-white and ambiguous margins. Demote only clearly grey backgrounds.
    if background == 'pure_white' and max(levels) <= 232:
        grey = round(median(levels))
        changes.update(background_kind='light_solid', background_color='#' + f'{grey:02X}' * 3,
                       background_note='原图两侧留白实测为中性浅灰。')
    run = _edge_run(image, person, labels, levels) if layout['crop'] == 'full_body' else 0
    if run:
        changes['crop'] = 'lower_edge_cut'
    if not changes:
        return layout, None
    return layout | changes, {'margin_levels': levels, 'bottom_run_width_ratio': run,
                              'before': {k: layout.get(k) for k in changes}, 'after': changes}
