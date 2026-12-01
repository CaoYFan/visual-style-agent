"""Archive ordered page evidence and verified original bytes for rendered product collectors."""
from contextlib import nullcontext
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit, urlunsplit

from .. import http_assets
from .category_rules import apparel_family
from ..collection_design import freeze_collection
from ..domain import AgentError, NeedsInput, Product, ProductUnavailable
from ..storage import atomic_write, file_hash, single_task_lock, write_json
from .contract import validate_product
from .dom_session import ProductSession
from .media_archive import cached_original, checkpoint_original, normalize_product_image
from .registry import identify, pinned


class DOMProductCollector:
    def __init__(self, options):
        self.options = options
        self.package = pinned(options, fallback=self.package_path.name)
        self.directory = Path(options.get('asset_directory', '.')).resolve()

    def snapshot(self, link, raw, *, require_category=True):
        if raw.get('unavailable'):
            raise ProductUnavailable('商品已下架或档期已结束')
        extraction_error = raw.get('group_error') or raw.get('region_error')
        media = self.package.config.media
        images = []
        def public_image(url):
            if url.startswith('//'):
                url = 'https:' + url
            parts = urlsplit(http_assets.https_url(url))
            if not any(parts.hostname == host or parts.hostname.endswith('.'+host) for host in media['hosts']):
                raise NeedsInput('needs_platform_update', '图位出现未验证的图片来源')
            return urlunsplit((parts.scheme, parts.netloc, parts.path, '', ''))
        for entry in raw['images']:
            url = public_image(entry['url'])
            original = public_image(entry.get('download_url', url))
            pattern = media.get('original_pattern')
            original_evidence = {}
            if media.get('original_from_zoom'):
                original = url
                original_evidence['original_evidence'] = 'original_unverified'
                if entry.get('zoom_url') and entry.get('zoom_larger') is True:
                    try:
                        zoom = public_image(entry['zoom_url'])
                    except (AgentError, ValueError):
                        zoom = url
                    thumb_key, zoom_key = (re.sub(pattern, '', urlsplit(u).path) for u in (url, zoom))
                    if thumb_key == zoom_key and zoom != url:
                        original = zoom
                        original_evidence['original_evidence'] = 'page_zoom'
            elif pattern:
                original = re.sub(pattern, r'\1', original, flags=re.I)
            if isinstance(media.get('placeholder'),str) and media['placeholder'] and media['placeholder'] in url:
                continue
            role = 'notice' if isinstance(media.get('notice'),str) and media['notice'] and media['notice'] in url else entry['role']
            images.append({**original_evidence, 'url': url, 'download_url': original, 'role': role,
                           'label': entry.get('label', '')[:120],
                           'sku_id': str(entry['sku_id']) if re.fullmatch(r'[0-9]{1,30}', str(entry.get('sku_id',''))) else None,
                           'order_evidence': entry['order_evidence']})
        candidates = []
        for url in raw.get('candidates', []):
            candidate = identify(url)
            if candidate and candidate['platform'] == link['platform'] and candidate['canonical_url'] not in candidates:
                candidates.append(candidate['canonical_url'])
        shop = raw.get('shop', '').strip()
        brand = raw.get('brand', '').strip()
        source = 'product_brand'
        if not brand and shop and self.package.config.model_extra.get('shop_brand_fallback') and not re.search('集合|买手|专营|多品牌', shop):
            brand, source = shop, 'shop_name'
        title = raw.get('title', '').strip()
        resolution = {}
        if (require_category and not extraction_error and brand and images and images[0]['role']=='main'
                and 'survey_meta' in raw and (self.package.path/'listing.json').is_file()):
            from .category_infer import collection_category
            resolution = collection_category(self.package, self.options, link['product_id'], raw)
            category = resolution['category']
        else:
            category = raw.get('category') or apparel_family(title)
        if not category and not resolution:
            category = next((word for word in self.package.config.model_extra.get('category_terms', []) if word in title), '')
        result = {**self.package.stamp, 'product_id': link['product_id'], 'source_url': link['canonical_url'],
                  'brand': brand, 'identity_source': source, 'category': category, 'title': title,
                  'shop': shop, 'images': images, 'skipped': raw.get('skipped', []),
                  'properties': raw.get('properties', {}), 'candidates': candidates, **resolution}
        for key in ('shop_source','store_type','colors'):
            if key in raw:
                result[key] = raw[key]
        if raw.get('shop_url'):
            shop_url = urlsplit(raw['shop_url'])
            if shop_url.hostname and shop_url.scheme in ('http','https') and not shop_url.username and not shop_url.password:
                query = parse_qs(shop_url.query)
                store_ids = [(key,values[0]) for key,values in query.items()
                             if key.lower() in {'shopid','shop_id','venderid'} and len(values)==1 and values[0].isdecimal()]
                result['shop_key'] = shop_url.hostname.lower() + shop_url.path.rstrip('/')
                if store_ids:
                    result['shop_key'] += '?' + '&'.join(k+'='+v for k,v in sorted(store_ids))
        if not brand:
            result.update(identity_source='unconfirmed', brand_status='品牌待确认')
        if extraction_error:
            result['region_error'] = extraction_error
        # Retain only page-derived product fields, including the evidence of a broken selector.
        write_json(self.directory/'.diagnostics'/(link['product_id']+'.json'), result)
        if extraction_error:
            raise NeedsInput('needs_platform_update', extraction_error)
        if not images or images[0]['role'] != 'main':
            raise NeedsInput('needs_platform_update', '主图区为空或首个图位不属于商品轮播')
        if not brand or (require_category and not category):
            raise NeedsInput('needs_evidence', '品牌待确认' if not brand else '品类待确认')
        return result

    def validate_url(self, url, *, session=None, preopened=False):
        link = identify(url)
        if not link or link['platform'] != self.package.config.id:
            return {'status': 'invalid', 'reason': 'unsupported_platform', 'identity': {}}
        with nullcontext(session) if session else ProductSession(self.options) as browser:
            try:
                info = self.snapshot(link, browser.read(url))
            except ProductUnavailable:
                return {'status': 'invalid', 'reason': 'product_unavailable', 'identity': {}}
            except NeedsInput as exc:
                return {'status': 'needs_input', 'reason': exc.reason, 'reason_detail': str(exc), 'identity': {}}
            return {'status': 'valid', 'reason': 'product_page_evidence', 'final_url': link['canonical_url'],
                    'identity': {'brand': {'namespace': link['platform'], 'name': info['brand']},
                                 'category': info['category'], 'product_id': link['product_id']}}

    def archive(self, info, product_id, download):
        ident = info['product_id']
        path = self.directory/(ident+'.source.json')
        capture = self.directory/(ident+'.capture.json')
        write_json(capture, {'authenticated': True, 'product': info})
        images = info['images']
        if len(images) > self.package.config.limits['max_images']:
            raise NeedsInput('needs_evidence', '商品图位数量超出完整冻结上限')
        gallery, duplicates, occurrences, hashes = [], [], [], set()
        variants = {'source_observed': any(r['role']=='sku' for r in images), 'source_truncated': False,
                    'selected_sku_id': None, 'skus': [], 'skcs': []}
        proof = self.package.stamp | {key: info[key] for key in ('product_id','source_url','brand','category','shop','title','identity_source','properties')}
        for key in ('shop_source','store_type','colors'):
            if key in info:
                proof[key] = info[key]
        proof.update(collection_dataset_version=1, media_scope='full', source='browser', page_sha256=file_hash(capture),
                     gallery=gallery, duplicate_sources=duplicates, media_occurrences=occurrences, variants=variants,
                     collection_status='partial', detected_media=len(images), missing_media=[], missing_modules=[],
                     region_notes={} if any(r['role']=='detail' for r in images) else {'detail':'页面未提供可核对的详情图'},
                     skipped=info['skipped'])
        write_json(path, proof)
        sku_images = {}
        total = 0
        for index, entry in enumerate(images, 1):
            url = entry['download_url']
            raw = cached_original(self.directory, url)
            if raw is None:
                raw = download(url)
            total += len(raw)
            if len(raw) > 25_000_000 or total > 100_000_000:
                raise NeedsInput('needs_evidence', '商品图片超过归档上限')
            pixels, kind, width, height, sha, original_sha = normalize_product_image(raw)
            checkpoint_original(self.directory, url, raw, original_sha, None)
            occurrences.append({'source_order':index,'role':entry['role'],'source_url':entry['url'],
                                'order_evidence':entry['order_evidence'],'label':entry['label']})
            if 'original_evidence' in entry:
                occurrences[-1].update(original_evidence=entry['original_evidence'], download_url=url)
            if sha in hashes:
                duplicates.append({'source_url':entry['url'],'role':entry['role'],'sha256':sha})
            else:
                stem = ident if not gallery else f'{ident}-{len(gallery)+1:02}'
                asset = self.directory/(stem+'.png')
                original = self.directory/(stem+'.original.'+{'JPEG':'jpg','PNG':'png','WEBP':'webp'}.get(kind,'image'))
                atomic_write(asset, pixels)
                atomic_write(original, raw)
                gallery.append({'source_url':entry['url'],'download_url':url,'role':entry['role'],'path':str(asset),
                                'sha256':sha,'width':width,'height':height,'original_path':str(original),'original_sha256':original_sha})
                hashes.add(sha)
            if entry['role']=='sku' and entry.get('sku_id'):
                asset=next(row for row in gallery if row['sha256']==sha)
                sku_images.setdefault(entry['sku_id'],[]).append({'source_url':entry['url'],'path':asset['path'],'sha256':sha})
            write_json(path, proof)
        variants['skus']=[{'sku_id':ident,'images':rows,'image_urls':[r['source_url'] for r in rows],
                           'skc_id':None,'skc_binding_conflict':False,'missing_image':False,'unarchived_image_urls':[]} for ident,rows in sku_images.items()]
        primary = gallery[0]
        proof.update(collection_status='complete', asset_sha256=primary['sha256'], original_sha256=primary['original_sha256'])
        write_json(path, proof)
        product = Product(id=product_id, brand=info['brand'],category=info['category'],series=self.options.get('series','unspecified'),
                          source_url=info['source_url'],asset=primary['path'],sha256=primary['sha256'],is_mock=False).model_dump()
        snapshot = freeze_collection(product)
        by_asset = {item['asset_id']:item['sha256'] for item in snapshot['assets']}
        validate_product(proof,[item | {'region':item['source_role'],'sha256':by_asset[item['asset_id']]} for item in snapshot['occurrences']])
        return product

    def collect_info(self, info, product_id, browser):
        def download(url):
            browser.check_risk()
            delivered=browser.delivered_image(url)
            if delivered is not None:
                return delivered
            browser.before_media_request()
            status, _, raw = http_assets.request(url, limit=25_000_000)
            if status in (401,403,429):
                browser.pause('platform_restricted')
            if status != 200:
                raise NeedsInput('needs_evidence', '页面列出的商品原图暂不可读取')
            return raw
        return self.archive(info, product_id, download)

    def collect(self, product_id, *, session=None):
        url = self.options['seed_url']
        link = identify(url)
        if product_id!='seed' and (self.directory/'collection-progress.json').is_file():
            for record in self.validate_reference_resume()['products']:
                if record['product']['id']==product_id:return record['product']
        if not link or link['platform'] != self.package.config.id or product_id not in ('seed', link['canonical_id'],link['product_id']):
            raise ProductUnavailable('商品身份与所提交链接不符')
        with nullcontext(session) if session else ProductSession(self.options) as browser:
            return self.collect_info(self.snapshot(link,browser.read(url)),product_id,browser)

    def validate_reference_resume(self):
        path=self.directory/'collection-progress.json'
        if not path.is_file():
            raise NeedsInput('collection_checkpoint','缺少可恢复的商品采集断点')
        progress=json.loads(path.read_bytes())
        binding={'seed_url':self.options['seed_url'],'account_id':self.options.get('account_id'),**self.package.stamp}
        if progress.get('binding')!=binding:
            raise NeedsInput('collection_checkpoint','商品、账号或平台包与断点不符')
        for record in progress['products']:
            product=record['product']
            source=Path(product['asset']).with_suffix('.source.json').resolve()
            if not source.is_relative_to(self.directory) or file_hash(source)!=record['source_sha256']:
                raise NeedsInput('collection_checkpoint','商品快照已变化')
            freeze_collection(product)
        return progress

    def discover(self, seed):
        if seed['source_url']!=self.options['seed_url']:
            raise ProductUnavailable('参考商品来源与种子不符')
        result=self.collect_reference_set()
        return [p for p in result['products'] if p['id']!='seed']

    def collect_reference_set(self, *, session=None, pilot_candidates=(), saved_products=None):
        seed_link = identify(self.options['seed_url'])
        extra = []
        for url in pilot_candidates:
            link = identify(url)
            if (not link or seed_link['platform'] != 'vip' or link['platform'] != 'vip'
                    or link['product_id'].partition('-')[0] != seed_link['product_id'].partition('-')[0]):
                raise AgentError('试采补充链接须属于种子的唯品会档期')
            if link['canonical_url'] != seed_link['canonical_url']:
                extra.append(link['canonical_url'])
        target = self.options.get('discovery_count',5)+1
        checkpoint=self.directory/'collection-progress.json'
        with single_task_lock(self.directory/'.reference-set-lock', reentrant=False), (nullcontext(session) if session else ProductSession(self.options)) as browser:
            if checkpoint.is_file() or self.options.get('require_resume_checkpoint'):
                progress=self.validate_reference_resume()
            else:
                progress={'binding':{'seed_url':self.options['seed_url'],'account_id':self.options.get('account_id'),**self.package.stamp},
                          'products':[],'visited':[]}
                write_json(checkpoint,progress)
            if extra:
                urls = list(dict.fromkeys([*progress.get('pilot_candidates', []), *extra]))
                if len(urls) > 20:
                    raise AgentError('单次试采最多保存 20 个补充候选')
                progress['pilot_candidates'] = urls
                write_json(checkpoint,progress)
            def remember(product):
                source=Path(product['asset']).with_suffix('.source.json')
                progress['products'].append({'product':product,'source_sha256':file_hash(source)})
                write_json(checkpoint,progress)
            if not progress['products']:
                seed=self.snapshot(seed_link,browser.read(seed_link['canonical_url']))
                progress['seed']={k:seed[k] for k in ('shop','brand','product_id','candidates')}
                if seed.get('shop_key'):
                    progress['seed']['shop_key'] = seed['shop_key']
                remember(self.collect_info(seed,'seed',browser))
            seed=progress['seed']
            known={r['product']['source_url'] for r in progress['products']}
            for ident,product in (saved_products or {}).items():
                if product['source_url'] not in known and product['id']!='seed':
                    freeze_collection(product)
                    remember(product|{'id':self.package.config.id+':'+ident})
                    known.add(product['source_url'])
            candidates = seed['candidates'][:20]
            if progress.get('pilot_candidates'):
                campaign_id = seed_link['product_id'].partition('-')[0]
                seed_urls = [url for url in candidates if (item := identify(url)) and item['platform']=='vip'
                             and item['product_id'].partition('-')[0]==campaign_id]
                candidates = list(dict.fromkeys([*seed_urls, *progress['pilot_candidates']]))[:20]
            for url in candidates:
                if len(progress['products']) >= target:
                    break
                link = identify(url)
                if url in known or url in progress['visited']:
                    continue
                campaign = self.package.config.model_extra.get('match_campaign',False)
                if campaign and link['product_id'].split('-')[0] != seed['product_id'].split('-')[0]:
                    continue
                try:
                    candidate = self.snapshot(link,browser.read(url))
                except ProductUnavailable:
                    candidate=None
                same_shop = candidate and (candidate['shop'] == seed['shop'] if candidate['shop'] and seed['shop'] else campaign)
                if same_shop and seed.get('shop_key'):
                    same_shop = seed['shop_key'] == candidate.get('shop_key')
                if same_shop and candidate['brand'].casefold()==seed['brand'].casefold():
                    remember(self.collect_info(candidate,link['canonical_id'],browser))
                    known.add(url)
                progress['visited'].append(url)
                write_json(checkpoint,progress)
            products=[r['product'] for r in progress['products']]
        archives = []
        for product in products:
            proof = Path(product['asset']).with_suffix('.source.json')
            variants = json.loads(proof.read_bytes())['variants']
            archives.append({'product_id':identify(product['source_url'])['canonical_id'],'manifest':str(proof),
                             'sha256':file_hash(proof),'sku_count':len(variants['skus']),'skc_count':0,'sku_with_images':sum(bool(v['images']) for v in variants['skus']),'skc_with_images':0})
        result = self.package.stamp | {'status':'collected','collection_dataset_version':1,'media_scope':'full','products':products,
                                      'product_archives':archives,'canonical_ids':[a['product_id'] for a in archives],
                                      'distinct_primary_hashes':len({p['sha256'] for p in products}),'target_products':target,
                                      'insufficient_products':len(products)<target,'model_calls':0,'image_generation_calls':0}
        write_json(self.directory/'reference-set.json',result)
        return result
