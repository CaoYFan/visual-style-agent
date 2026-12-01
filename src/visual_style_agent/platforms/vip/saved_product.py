from ..saved_pages import parse


def role(attrs,ancestry):
    cls=attrs.get('class','')
    if 'J-picSlider-items' in ancestry and 'J-mer-smallImg' in cls:
        return 'sku' if attrs.get('_owner') and attrs['_owner']!=attrs['_product_id'].split('-')[-1] else 'main'
    if 'img-detail-images' in cls:return 'detail'
    if 'color-pic-wrapper' in ancestry:return 'sku'


def parse_page(*args,**kwargs):
    return parse(*args,role_for=role,**kwargs)
