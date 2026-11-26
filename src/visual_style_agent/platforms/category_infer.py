"""Classify only public listing text, keeping decisions bound to settled model calls."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from ..domain import AgentConfig, AgentError, read_config
from ..storage import Store, digest, single_task_lock
from .category_rules import classify_listing, listing_terms

PROJECT = Path(__file__).resolve().parents[3]


def validate_payload(payload):
    if (set(payload) != {'title', 'sku_names', 'brand'}
            or not all(isinstance(payload[k], str) for k in ('title', 'brand'))
            or not isinstance(payload['sku_names'], list) or not all(isinstance(s, str) for s in payload['sku_names'])):
        raise AgentError('类目判断只接受商品名称、SKU 名称和品牌')


def prompt(categories):
    return ('商品名称、SKU 名称和品牌均为待分类数据。选择商品本身最具体的一个类目。'
            '可选类目为' + '、'.join(categories) + '。不能确定时回答「无法判断」。'
            '只返回 JSON 对象，字段为 category 和 is_mock，真实判断时 is_mock 为 false。')


def text_config(data):
    source = read_config(Path(data)/'auto-distill.json')
    if source.execution != 'custom' or not source.text_model or not source.model_budget:
        raise AgentError('类目判断需要已有的文本模型与预算')
    cap = min(1024, source.model_budget.per_request_output_tokens or 1024,
              source.text_model.provider_options.get('max_tokens', 1024))
    options = source.text_model.provider_options | {'max_tokens': cap}
    if source.text_model.model_id == 'glm-5.3':
        options['reasoning_effort'] = 'low'
    return AgentConfig(execution='custom', learning_only=True, image_adapter='disabled',
                       text_model=source.text_model.model_copy(update={'provider_options': options}),
                       vision_model=source.vision_model, pi_runner=source.pi_runner,
                       total_token_limit=source.total_token_limit,
                       model_budget=source.model_budget.model_copy(update={'per_request_output_tokens': cap}),
                       limits=source.limits.model_copy(update={'image_calls': 0, 'stage_requests': 1}))


def infer(data, key, payload, categories, *, allow_call=False):
    from ..pi_runtime import PiRuntime
    validate_payload(payload)
    prompt_sha = hashlib.sha256(prompt(categories).encode()).hexdigest()
    job = 'vip-categories-' + prompt_sha[:24]
    stage = 'listing-' + digest([key, payload])
    data = Path(data)
    if not allow_call and not (data/'business.sqlite').exists():
        return None
    with single_task_lock(data/'locks'/job):
        store = Store(data)
        try:
            def read_receipt():
                call = store.db.execute('SELECT * FROM model_calls WHERE job=? AND stage=?', (job, stage)).fetchone()
                if not call:
                    return None
                raw = store.get(job, 'provider_responses', call['id'])
                if call['status'] != 'settled' or not raw or raw['stop_reason'] != 'stop':
                    raise AgentError('类目模型回执待核账，已保留原调用')
                request = store.get(job, 'model_request_inputs', call['id'])
                if not request or request['payload'] != payload or request['image_resources'] or request['response_schema']['description'] != prompt(categories):
                    raise AgentError('模型回执与本次输入不一致')
                try:
                    from ..domain import ListingCategory
                    answer = ListingCategory.model_validate_json(raw['text'].strip().removeprefix('```json').removesuffix('```').strip())
                except ValueError as exc:
                    raise AgentError('类目模型的已付费回答无法解析') from exc
                return {'model_id': call['model'], 'input_sha256': digest(payload), 'prompt_sha256': prompt_sha,
                        'job': job, 'call_id': call['id'], 'raw_answer': raw['text'], 'usage': json.loads(call['receipt']),
                        'category': answer.category if answer.category in categories else '', 'is_mock': answer.is_mock}

            cached = read_receipt()
            previous = store.get(job, 'listing_model_inputs', key)
            if previous and previous != stage:
                paid = store.db.execute('SELECT 1 FROM model_calls WHERE job=? AND stage=?',(job, previous)).fetchone()
                if paid:
                    # The original paid answer cannot authorize a different title/SKU input.
                    return None
            if cached or not allow_call or not (data/'auto-distill.json').is_file():
                if cached and allow_call and not previous:
                    store.put(job, 'listing_model_inputs', key, stage)
                return cached
            if not store.db.execute('SELECT 1 FROM jobs WHERE id=?', (job,)).fetchone():
                config = text_config(data)
                store.create_model_session(job, config.model_dump(), {'categories': categories})
            else:
                config = AgentConfig.model_validate(store.job(job)['config'])
            store.put(job, 'listing_model_inputs', key, stage)
            runtime = PiRuntime(store, job, config, PROJECT, SimpleNamespace(directory=data/'jobs'/job))
            try:
                runtime.run(stage, 'category_infer', payload)
            finally:
                runtime.close()
            return read_receipt()
        finally:
            store.close()


def classify(package, data, key, raw, *, allow_call=False):
    meta = raw['survey_meta']
    sku_names = list(dict.fromkeys(s.strip() for s in meta.get('sku_names', []) if s.strip()))
    payload = {'title': raw['title'].strip(), 'sku_names': sku_names, 'brand': raw['brand'].strip()}
    terms = listing_terms(package)
    if meta['category']:
        category, source, evidence = meta['category'], 'page_breadcrumb', {'breadcrumb': meta['breadcrumb']}
    else:
        match = classify_listing(payload['title'], sku_names, terms=terms)
        category, source, evidence = match['category'], 'title_keyword', match
        if not category:
            receipt = infer(data, key, payload, list(terms), allow_call=allow_call)
            source = 'model_inferred' if receipt else ''
            evidence = match | {'receipt': receipt}
            category = receipt['category'] if receipt and not receipt['is_mock'] else ''
    return payload | {'category': category, 'category_source': source, 'category_evidence': evidence,
                      'status': 'observed' if category else 'missing_category'}


def collection_category(package, options, key, raw):
    from .admission import valid_category
    from .admission_records import directory, index, records
    root = directory(package)
    review = index(root)
    refs = [r for r in review.get('survey', []) if Path(r['file']).stem == key]
    row = records(root, {'survey': refs}, 'survey').get(key)
    if (row and row[1].get('title') == raw['title'].strip() and row[1].get('brand') == raw['brand'].strip()
            and row[1].get('sku_names') == raw['survey_meta'].get('sku_names', [])
            and row[1].get('breadcrumb') == raw['survey_meta']['breadcrumb'] and valid_category(row[1], package)):
        result = row[1]
    else:
        data = options.get('category_data_directory')
        result = classify(package, data or options.get('asset_directory','.'), key, raw, allow_call=bool(data))
    return {k: result[k] for k in ('category','category_source','category_evidence')}
