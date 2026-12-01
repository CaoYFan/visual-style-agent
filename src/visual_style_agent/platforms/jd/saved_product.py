from ..saved_pages import parse


def role(attrs,ancestry):
    cls=attrs.get('class','')
    if ('spec-list' in ancestry and 'video' not in ancestry):return 'main'
    if any(s in ancestry for s in ('J-detail-content','J-detail-con','detail-content')):return 'detail'
    if 'choose-attr-1' in ancestry:return 'sku'


def parse_page(*args,**kwargs):
    return parse(*args,role_for=role,**kwargs)
