"""Archive only the variant fields exposed on the matched product page."""

from itertools import zip_longest
import re

from .domain import AgentError


def rows(value, limit):
    return [row for row in value[:limit] if isinstance(row,dict)] if isinstance(value,list) else []


def variant_id(value):
    return str(value) if type(value) in (int,str) and re.fullmatch(r'[0-9]{1,30}',str(value)) else None


def image_url(row):
    from .tmall_browser import media_url

    value=row.get('image')
    if not isinstance(value,str) or not value or len(value)>4096:return None
    try:return media_url(value)
    except (AgentError,ValueError):return None


def sku_rows(base):
    if not isinstance(base,dict):return {}
    fields=('pid','vid','skuId','skcId','propPath','image')
    def copy(row):
        return {key:row[key] for key in fields if type(row.get(key)) in (str,int) and len(str(row[key]))<=4096}
    return {
        'props':[copy(prop) | {'values':[copy(value) for value in rows(prop.get('values'),200)]}
            for prop in rows(base.get('props'),20)],
        'skus':[copy(row) for row in rows(base.get('skus'),1000)],
        'skcs':[copy(row) for row in rows(base.get('skcs'),200)],
        'source_truncated':base.get('source_truncated') is True or any(
            isinstance(base.get(key),list) and len(base[key])>limit for key,limit in (('props',20),('skus',1000),('skcs',200)))
            or any(isinstance(prop.get('values'),list) and len(prop['values'])>200 for prop in rows(base.get('props'),20)),
    }


def catalogue(sources, selected):
    """Use explicit IDs and bindings. A colored option alone is not an SKC ID."""
    sku={};skc={};truncated=False;observed=False
    for raw in sources:
        base=sku_rows(raw)
        if not base:continue
        observed=True
        truncated=truncated or base['source_truncated']
        choices={}
        for prop in base['props']:
            pid=variant_id(prop.get('pid'))
            if not pid:continue
            for value in prop['values']:
                vid=variant_id(value.get('vid'));url=image_url(value)
                if vid and url:choices[f'{pid}:{vid}']=url
        for row in base['skcs']:
            ident=variant_id(row.get('skcId'))
            if ident:
                images=skc.setdefault(ident,set())
                if url:=image_url(row):images.add(url)
        for row in base['skus']:
            ident=variant_id(row.get('skuId'))
            if not ident:continue
            variant=sku.setdefault(ident,{'paths':set(),'skcs':set(),'images':set()})
            path=row.get('propPath')
            if isinstance(path,str) and re.fullmatch(r'\d{1,30}:\d{1,30}(;\d{1,30}:\d{1,30}){0,19}',path):
                variant['paths'].add(path)
                variant['images'].update(choices[key] for key in path.split(';') if key in choices)
            if url:=image_url(row):variant['images'].add(url)
            if group:=variant_id(row.get('skcId')):variant['skcs'].add(group)
    if selected:sku.setdefault(selected,{'paths':set(),'skcs':set(),'images':set()})
    skc_members={}
    for ident,variant in sku.items():
        if len(variant['skcs'])==1:
            group=next(iter(variant['skcs']))
            skc.setdefault(group,set()).update(variant['images'])
            skc_members.setdefault(group,[]).append(ident)
    return {
        'selected_sku_id':selected,'source_observed':observed,'source_truncated':truncated,
        'skus':[{'sku_id':key,'property_paths':sorted(row['paths']),'skc_id':next(iter(row['skcs'])) if len(row['skcs'])==1 else None,
            'skc_binding_conflict':len(row['skcs'])>1,'image_urls':sorted(row['images'])} for key,row in sku.items()],
        'skcs':[{'skc_id':key,'sku_ids':skc_members.get(key,[]),'image_urls':sorted(images)} for key,images in skc.items()],
    }


def variant_sources(assets, variants):
    seen={row['url'] for row in assets};extra=[]
    for key,role in (('skus','sku'),('skcs','skc')):
        for row in variants[key]:
            for url in row['image_urls']:
                if url not in seen:
                    seen.add(url);extra.append({'url':url,'role':role})
    regular=[row for row in assets if row['role'] not in {'detail','notice'}]
    details=[row for row in assets if row['role']=='detail']
    # Keep the original primary first and give each image group room under the existing cap.
    mixed=[row for group in zip_longest(details,extra,regular[1:]) for row in group if row is not None]
    return regular[:1]+mixed+[row for row in assets if row['role']=='notice']


def archive(variants, gallery, duplicates):
    by_hash={row['sha256']:row for row in gallery}
    by_url={row['source_url']:row for row in gallery}
    by_url.update({row['source_url']:by_hash[row['sha256']] for row in duplicates if row['sha256'] in by_hash})
    result={key:variants[key] for key in ('selected_sku_id','source_observed','source_truncated')}
    for key in ('skus','skcs'):
        result[key]=[row | {'images':[
            {'source_url':url,'path':by_url[url]['path'],'sha256':by_url[url]['sha256']} for url in row['image_urls'] if url in by_url],
            'missing_image':not row['image_urls'],
            'unarchived_image_urls':[url for url in row['image_urls'] if url not in by_url]} for row in variants[key]]
    return result
