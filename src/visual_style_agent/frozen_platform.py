"""Read a previously collected, frozen product set. No browser or HTTP client."""
from hashlib import sha256
from pathlib import Path
import json
from .domain import AgentError,Product,ProductUnavailable
from .storage import file_hash


FROZEN_ADAPTER = 'visual_style_agent.frozen_platform:FrozenPlatform'


def uses_frozen_handoff(config):
    return (config.platform_adapter == FROZEN_ADAPTER
            and bool(config.platform_options.get('reference_manifest_sha256')))


class FrozenPlatform:
    def __init__(self,options):
        self.path=Path(options['reference_manifest']).resolve()
        raw=self.path.read_bytes()
        self.hash=sha256(raw).hexdigest()
        if options.get('reference_manifest_sha256',self.hash)!=self.hash:raise AgentError('Frozen reference manifest changed')
        document=json.loads(raw)
        if document.get('status')!='collected':raise AgentError('Reference collection is not complete')
        self.products=[Product.model_validate(row).model_dump() for row in document['products']]
        if len(self.products)<2 or any(len({p[k] for p in self.products})!=len(self.products) for k in ['id','source_url','sha256']):raise AgentError('Frozen references must be distinct')
        self.archive_hashes={}
        if options.get('reference_manifest_sha256') and document.get('collection_dataset_version')==1:
            archives=document.get('product_archives',[])
            sources={Path(p['asset']).resolve().with_suffix('.source.json') for p in self.products}
            receipts={Path(row['manifest']).resolve():row['sha256'] for row in archives}
            if len(archives)!=len(sources) or set(receipts)!=sources:
                raise AgentError('Frozen product archive inventory differs from the reference manifest')
            if any(not path.is_relative_to(self.path.parent) or not path.is_file() or file_hash(path)!=expected
                   for path,expected in receipts.items()):
                raise AgentError('Frozen product archive changed or escaped its dataset')
            self.archive_hashes=receipts
        if options.get('seed_url'):
            from .intake import canonical_url
            if canonical_url(options['seed_url'])!=canonical_url(self.products[0]['source_url']):raise AgentError('Submitted seed URL differs from the frozen collection')

    def validate_url(self,url):
        from .intake import canonical_url
        from .platforms.registry import identify
        seed=self.collect('seed')
        if canonical_url(url)!=canonical_url(seed['source_url']):return {'status':'invalid','reason':'outside_frozen_seed','identity':{}}
        link=identify(url)
        return {'status':'valid','reason':'frozen_collection_evidence','final_url':canonical_url(url),
                'identity':{'brand':{'namespace':link['platform'] if link else 'frozen','name':seed['brand']},'category':seed['category'],
                            'product_id':link['product_id'] if link else seed['id']}}

    def collect(self,product_id):
        if file_hash(self.path)!=self.hash:raise AgentError('Frozen reference manifest changed')
        product=self.products[0] if product_id=='seed' else next((p for p in self.products[1:] if p['id']==product_id),None)
        if product is None:raise ProductUnavailable('Product is outside the frozen reference set')
        path=Path(product['asset']).resolve()
        if not path.is_relative_to(self.path.parent) or not path.is_file() or file_hash(path)!=product['sha256']:raise AgentError('Frozen product asset changed or escaped its dataset')
        if self.archive_hashes:
            source=path.with_suffix('.source.json').resolve()
            if source not in self.archive_hashes or not source.is_file() or file_hash(source)!=self.archive_hashes[source]:
                raise AgentError('Frozen product archive changed or escaped its dataset')
        return product|{'id':product_id}

    def discover(self,seed):
        if file_hash(self.path)!=self.hash:raise AgentError('Frozen reference manifest changed')
        if seed['source_url']!=self.products[0]['source_url'] or seed['sha256']!=self.products[0]['sha256']:raise AgentError('Frozen seed identity changed')
        return [{k:p[k] for k in ['id','brand','category','series','source_url']} for p in self.products[1:] if p['brand']==seed['brand']]
