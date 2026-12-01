from ..saved_pages import parse


def role(attrs,ancestry):
    cls=attrs.get('class','')
    if 'thumbnailPic--' in cls and 'thumbnailItem--' in ancestry:return 'main'
    if 'descV8-singleImage-image' in cls:return 'detail'
    if 'valueItemImg--' in cls:return 'sku'


def parse_page(*args,**kwargs):
    return parse(*args,role_for=role,**kwargs)
