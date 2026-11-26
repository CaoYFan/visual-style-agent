"""Apparel scope and category coverage shared by collection workers."""
import re


def apparel_family(text):
    text=(text or '').casefold()
    groups={'袜子':('篮球袜','运动袜','袜子'),'鞋':('篮球鞋','运动鞋','跑鞋','鞋履','鞋'),
            '帽':('棒球帽','鸭舌帽','帽子'),'裤子':('裤装','裤子','短裤','长裤','卫裤','牛仔裤','紧身裤','打底裤','防撞裤','篮球裤'),
            '裙':('连衣裙','半身裙'),'卫衣':('卫衣','连帽衫'),'衬衫':('衬衣','衬衫'),
            'T恤':('t恤','短袖t','体恤'),'运动上衣':('紧身衣','压缩衣','球衣','篮球服','训练服','运动上衣'),
            '羽绒服':('羽绒服',),'外套':('夹克','外套','冲锋衣')}
    return next((family for family,words in groups.items() if any(word in text for word in words)),'')


def sports_equipment(category, title):
    evidence=(category or '')+' '+(title or '')
    return not apparel_family(evidence) and bool(re.search(
        r'标准球|比赛用球|训练用球|(?:篮球|足球|排球).{0,24}(?:[3-7]号|[Pp][Uu]球|皮球)|[3-7]号.{0,12}(?:篮球|足球|排球)',evidence))


def diverse_catalog(candidates,seed_category):
    seen={apparel_family(seed_category)}
    preferred=[]
    rest=[]
    for row in candidates:
        if sports_equipment(row.get('category'),row.get('title')):continue
        kind=apparel_family(row.get('category') or row.get('title',''))
        if kind and kind not in seen:
            seen.add(kind)
            preferred.append(row)
        else:rest.append(row)
    return preferred+rest


def listing_terms(package=None):
    """The vocabulary is part of the content-addressed VIP package."""
    import json
    from pathlib import Path
    directory = package.path if package else Path(__file__).parent/'vip'
    return json.loads((directory/'listing.json').read_bytes())


def classify_listing(title, sku_names, *, terms=None):
    terms = terms or listing_terms()
    text = '\n'.join([title, *sku_names]).casefold()
    hits = {category: [word for word in aliases if word.casefold() in text]
            for category, aliases in terms.items()}
    hits = {category: words for category, words in hits.items() if words}
    # Generic garment forms can describe the same specific product.
    for specific, generic in [('羽绒服', '外套'), ('羽绒裤', '裤子')]:
        if specific in hits:
            hits.pop(generic, None)
    return {'category': next(iter(hits)) if len(hits) == 1 else '',
            'matched_terms': [word for words in hits.values() for word in words],
            'conflict': len(hits) > 1}
