"""Start an independent workbench image set from a specific approved Skill card."""
from pathlib import Path
from zipfile import BadZipFile

from PIL.Image import DecompressionBombError

from . import collection_handoff as handoff
from .domain import AggregateBudget, AgentError
from .skill_albums import albums, choose_album
from .skill_layers import overlay_inputs
from .intake import freeze_image, normalized
from .service import ServiceError
from .skills import load_skill
from .storage import digest, file_hash
from .workbench_collection import record
from .workbench_data import SKILL_RECORDS, WorkbenchView
from .workbench_effects import LIBRARY_GENERATION


SAMPLE_TARGETS = {
    'gray-polo': {'title':'灰色长袖 Polo 衫', 'category':'男装长袖 Polo 衫', 'colors':['灰色'], 'sizes':['S','M','L']},
    'gray-green-wide-leg-pants': {'title':'灰绿色女装阔腿长裤', 'category':'女装阔腿长裤', 'colors':['灰绿色'], 'sizes':[]},
}


def sample_path(root, ident):
    if not isinstance(ident,str) or ident not in SAMPLE_TARGETS:return None
    directory = root / 'workbench-samples'
    path = directory / (ident + '.png')
    if path.resolve() == path and path.is_file():return path
    return None


def samples(root):
    result = []
    for ident, sample in SAMPLE_TARGETS.items():
        if path := sample_path(root, ident):
            sha = file_hash(path)
            result.append({'id':ident, 'sha256':sha, 'url':f'/v1/workbench/skill-samples/{ident}/{sha}'} | sample)
    return result


def checked_sample(root, ident, sha):
    path = sample_path(root, ident)
    if not path:raise ServiceError(404, '找不到此测试样图。')
    if file_hash(path) != sha:raise ServiceError(409, '测试样图已更新，请重新选择。')
    return path


def generation_inputs(service, source_id, card_sha, *, real_only=False):
    view = WorkbenchView(service, real_only=real_only)
    store = service.store
    archived = next((card for card in view.history.index().get('skills', [])
                     if card['source_id'] == source_id and card['id'] == card_sha), None)
    if archived:
        if archived['status'] != 'approved':
            raise ServiceError(409, 'Skill 尚未通过审核。')
        artifact = {'sha256':card_sha, 'archive':str(view.history.file(card_sha + '.skill'))}
        source_config = None
    else:
        source = view.job(source_id)
        card = next((card for card in view.skills([source]) if card['id'] == card_sha), None)
        if not card or card['status'] != 'approved':
            raise ServiceError(409, 'Skill 版本已更新或尚未通过审核，请刷新后重试。')
        artifact = store.get(source_id, 'skill_artifacts', card_sha)
        if not artifact:
            export = next((row for kind in SKILL_RECORDS[1:] for row in store.records(source_id, kind)
                           if row['sha256'] == card_sha), {})
            artifact = store.get(source_id, 'skill_artifacts', export.get('source_artifact_sha256', ''))
        if not artifact:
            raise ServiceError(409, '找不到该版本对应的运行时 Skill。')
        try:
            artifact = artifact | {'archive':str(service.artifact(source_id, artifact['sha256']))}
        except OSError as error:
            raise ServiceError(409, 'Skill 归档无法读取或已变化。') from error
        source_config = source['config']

    try:
        loaded = load_skill(artifact)
    except (AgentError, BadZipFile, OSError, ValueError, KeyError) as error:
        raise ServiceError(409, 'Skill 归档无法读取或已变化。') from error
    if real_only and loaded['is_mock']:
        raise ServiceError(404, '找不到这个 Skill。')
    if not loaded['learning_evidence']:
        raise ServiceError(409, '此版本没有可验证的学习证据。')
    choices = albums(loaded)
    if not choices:raise ServiceError(409,'此 Skill 缺少已归档的主图相册。')
    auto = handoff.auto_config(store.root)
    if auto is None:
        raise ServiceError(409, '缺少出图配置（auto-distill.json）。')
    base_config = source_config if source_config is not None else auto.model_dump()
    if loaded['is_mock'] != (base_config['execution'] == 'mock') or base_config['execution'] != auto.execution:
        raise ServiceError(409, 'Skill 与当前出图配置的执行模式不符。')
    config = handoff.effect_config(base_config | {'production_workflow_version':2}, auto, main_only=True)
    if config.image_adapter == 'disabled' or not config.limits.image_calls:
        raise ServiceError(409, '当前出图配置尚未启用图片生成。')
    artifact = artifact | {'reference_count':len(loaded['learning_evidence']['rounds'])}
    seed = next(row for row in loaded['reference_index'] if row['id'] == 'seed')
    return config, artifact, seed, choices


def generation_scope(service, source_id, seed):
    """Keep the source task's budget when there is a live queue record."""
    db = service.store.db
    source = db.execute('SELECT task_id,scope_id FROM runs WHERE id=?', (source_id,)).fetchone()
    if source:
        task, scope = source['task_id'], source['scope_id']
    else:
        matching = db.execute('SELECT t.id,b.name FROM brand_tasks t JOIN brands b ON t.brand_id=b.id').fetchall()
        tasks = [row['id'] for row in matching if normalized(row['name']) == normalized(seed['brand'])]
        if len(tasks) > 1:
            raise ServiceError(409, '历史 Skill 对应多个品牌任务，无法判定出图预算归属。')
        if tasks:
            task = tasks[0]
        else:
            _, task = service.scheduler.intake.brand({'namespace':'workbench-history', 'name':seed['brand']})
        category, series, substyle = normalized(seed['category']), normalized(seed['series']), 'unspecified'
        scope = 'scope-' + digest([task, category, series, substyle])[:20]
        db.execute('INSERT OR IGNORE INTO learning_scopes VALUES(?,?,?,?,?)', (scope, task, category, series, substyle))
        service.scheduler.intake.budget('task', task, AggregateBudget().model_dump())
    scope_row = db.execute('SELECT * FROM learning_scopes WHERE id=?', (scope,)).fetchone()
    return {'id':source_id, 'task_id':task, 'scope_id':scope, 'snapshot':{'scope':dict(scope_row) | {'brand':seed['brand']}},
            'seed':seed.get('source_url') or seed['id']}


def start_generation(service, source_id, card_sha, body):
    product = body.get('product_info')
    handoff.product_brief(product, optional_sizes=True)
    config, artifact, seed, choices = generation_inputs(service, source_id, card_sha)
    if blocked := handoff.effect_start_block(config):raise ServiceError(409, blocked)
    album = choose_album(choices, product['category'], body.get('album_id'))
    ready = sum(not slot['blocked_reason'] for slot in album['slots'])
    if not ready:raise ServiceError(409,'该相册需要补齐逐图模板后才能开始出图。')
    if ready!=len(album['slots']) and body.get('allow_partial_plan') is not True:
        raise ServiceError(409,'参考相册含待补图位，请确认先生成可执行图位。')
    if body.get('album_sha256',album['sha256'])!=album['sha256']:
        raise ServiceError(409,'相册预检已更新，请刷新后提交。')
    if ready>config.limits.image_calls:
        raise ServiceError(409,'可执行主图数超过当前图片调用上限。')
    sample = 'sample_id' in body or 'sample_sha256' in body
    if sample == ('data' in body):raise ServiceError(400, '请只选择一张测试样图或上传一张商品原图。')
    try:
        if sample:
            source_path = checked_sample(service.store.root, body.get('sample_id'), body.get('sample_sha256'))
            target = service.asset_path(Path(freeze_image(service.store.root, str(source_path))).stem)
            checked_sample(service.store.root, body.get('sample_id'), body.get('sample_sha256'))
        else:
            target = service.upload_asset(body)
    except (OSError, DecompressionBombError) as error:
        raise ServiceError(400, '无法读取商品图，请上传有效的 PNG、JPEG 或 WebP 图片。') from error
    source = generation_scope(service, source_id, seed)
    request = {'album_id':album['id'],'album_sha256':album['sha256'],'product_category':product['category'],
               'target_sha256':file_hash(target),'overlays':overlay_inputs(service.store.root,body,config,album),'colors':product['colors']}
    effect = handoff.queue_effect(service.store, service.scheduler, source, config, artifact, target, product, album_generation=request)
    record(service.store, effect['run_id'], LIBRARY_GENERATION, 'current', effect)
    return {'run_id':effect['run_id']}
