"""Portable album slots derived from frozen sections and actual frame geometry."""
from collections import Counter, defaultdict
from statistics import median

from .domain import ROLE_LABELS

ROLE_ALIASES = {'infographic':'information'}
VIEW_LABELS = {'front':'正面', 'back':'背面', 'side':'侧面'}


def role_name(role):
    role = ROLE_ALIASES.get(role, role)
    return role if role in ROLE_LABELS else 'unknown'


def views(frame):
    return tuple(sorted({m['facing'] for m in frame.get('models', []) if m.get('facing') in VIEW_LABELS}))


def wireframe_path(slot_id):
    return 'assets/wireframes/'+slot_id.replace('_','-')+'-01.svg'


def wireframe(frame):
    boxes = [(b, '商品') for b in frame['garments']]
    boxes += [(m['box'], '人物') for m in frame['models']]
    boxes += [(label['box'], '标签') for label in frame['labels']]
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">' + ''.join(
        f'<rect x="{box["x"]*100:.2f}" y="{box["y"]*100:.2f}" width="{box["width"]*100:.2f}" '
        f'height="{box["height"]*100:.2f}" fill="none" stroke="#273d36"><title>{label}</title></rect>'
        for box, label in boxes) + '</svg>').encode()


def build_slot_blueprint(loaded, numbers, rules, recipes):
    frames = (loaded.get('presentation') or {}).get('templates', [])
    recipes_by_asset = defaultdict(list)
    allowed = {row['id'] for row in recipes}
    for recipe in loaded['recipes']:
        if recipe['id'] in allowed:
            recipes_by_asset[recipe.get('source_asset_id')].append(recipe)
    templates = defaultdict(list)
    for f in frames:
        key = role_name((f.get('classification') or {}).get('image_role')), views(f)
        templates[key].append(f)
    samples, albums = defaultdict(dict), []
    observed_frames = defaultdict(list)
    exact_templates = defaultdict(list)
    templates_by_source = {f.get('source_sha256'):f for f in frames if f.get('source_sha256')}
    products = (loaded.get('collections') or {}).get('products', [])
    for product in products:
        number = numbers[product['product_id']]
        design = product['design']
        sequence = {s['occurrence_id']: s for s in design['sequence']}
        sections = (design.get('structure') or {}).get('sections') or [{'occurrence_ids':list(sequence)}]
        by_asset = {f['asset_id']:f.get('presentation') or {} for f in design.get('frames', [])}
        roles, segment_roles = [], []
        assets = {a['asset_id']: a['sha256'] for a in product.get('assets', [])}
        for section_index, section in enumerate(sections):
            segment = []
            members = [sequence[ident] for ident in section['occurrence_ids'] if sequence[ident]['role']!='platform_notice']
            if not members:
                continue
            roles_in_section = [role_name(row['role']) for row in members]
            # A hero-led mixed section is the opening presentation. Other
            # mixed sections inherit the dominant observed image role.
            section_role = 'hero' if roles_in_section[0]=='hero' else Counter(roles_in_section).most_common(1)[0][0]
            for occurrence in section['occurrence_ids']:
                row = sequence[occurrence]
                if row['role'] == 'platform_notice':
                    continue
                role = role_name(row['role'])
                frame = by_asset.get(row['asset_id'], {})
                template = templates_by_source.get(assets.get(row['asset_id']))
                required = views(frame) or views(template or {})
                key = section_role, role, required
                if template and views(template) == required:
                    exact_templates[key].append(template)
                if frame:
                    observed_frames[key].append(frame)
                samples[key].setdefault(number, []).append((section_index + len(segment)/len(members)) / len(sections))
                roles.append(role)
                segment.append(role)
            if segment:
                segment_roles.append(segment)
        albums.append({'product': number, 'roles': roles, 'sections': segment_roles})
    if not products:
        for key, candidates in templates.items():
            for frame in candidates:
                number = numbers[frame['product_id']]
                samples[(key[0], *key)].setdefault(number, []).append(frame.get('source_order', 1))
    album_count = len(products) or len({f['product_id'] for f in frames})
    slots, files = [], {}
    def position(key):
        return median(first[0] for first in samples[key].values()), key
    for idx, key in enumerate(sorted(samples, key=position), 1):
        section, role, required = key
        counts = samples[key]
        ident = '-'.join((section, role, *required) if section!=role else (role, *required))
        name = ROLE_LABELS[role] + ''.join(VIEW_LABELS[v] for v in required)
        candidates = exact_templates[key] + templates.get((role,required), [])
        candidates = sorted(candidates, key=lambda f: not bool(recipes_by_asset.get(f['asset_id'])))
        frame = next(iter(candidates or observed_frames[key]), None)
        wire = None
        if frame and any(frame.get(k) for k in ('garments','models','labels')):
            wire = wireframe_path(ident)
            files[wire] = wireframe(frame)
        bound = recipes_by_asset.get(frame['asset_id'], []) if frame else []
        bound_ids = {i for recipe in bound for i in recipe['rule_ids']}
        supported = sorted(counts)
        quantities = list(map(len, counts.values()))
        slots.append({'id':ident, 'role':role, 'title':name, 'section':ROLE_LABELS[section], 'order':idx,
                      'count_range':[min(quantities) if len(counts)==album_count else 0,max(quantities)],
                      'required_views':list(required), 'confirm_view':not required and role in {'hero','worn','flatlay','detail','unknown','other'},
                      'wireframe':wire, 'recipe_ids':[r['id'] for r in bound],
                      'rule_topics':sorted({r['topic'] for r in rules if r['id'] in bound_ids and r.get('topic')}),
                      'support':supported, 'certainty':'确定' if len(supported)>=2 else '不确定'})
    return {'slots':slots}, albums, files
