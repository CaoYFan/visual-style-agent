from copy import deepcopy

import pytest
from PIL import Image, ImageDraw

from visual_style_agent.domain import AgentError
from visual_style_agent.storage import file_hash
from visual_style_agent.studio_measurement import studio_measurement
from visual_style_agent.visual_distill import inference_section


def portrait(tmp_path, *, level=222, end=299, decoration=None):
    width, height = 200, 300
    frame = Image.new('RGB', (width, height), (level,)*3)
    draw = ImageDraw.Draw(frame)
    draw.rectangle((75, 20, 124, end), fill='#303030')
    if decoration:
        decoration(draw)
    path = tmp_path/'portrait.png'
    frame.save(path)
    layout = {'role': 'worn', 'crop': 'full_body', 'background_kind': 'pure_white',
              'light_kind': 'studio_soft', 'background_color': '#F5F5F5', 'background_note': '', 'labels': [],
              'people': [{'box': {'x': .30, 'y': .05, 'width': .4, 'height': .95}}]}
    return layout, {'path': str(path), 'sha256': file_hash(path)}


@pytest.mark.parametrize('level,kind', [(222,'light_solid'), (232,'light_solid'),
                                         (233,'pure_white'), (246,'pure_white')])
def test_portrait_measured_from_both_margins_and_last_row(tmp_path, level, kind):
    layout, asset = portrait(tmp_path, level=level)
    before = deepcopy(layout)
    measured, audit = studio_measurement(layout, asset)
    assert measured['crop'] == 'lower_edge_cut' and measured['background_kind'] == kind
    assert audit['bottom_run_width_ratio'] == .25 and audit['margin_levels'] == [level]*10
    if kind == 'light_solid':
        assert measured['background_color'] == '#' + f'{level:02X}' * 3
        assert audit['before']['background_kind'] == 'pure_white'
    assert layout == before
    assert studio_measurement(measured, asset) == (measured, None)


@pytest.mark.parametrize('end,decoration', [
    (298, None),  # A complete shoe with only one row of background underneath.
    (294, lambda d: d.rectangle((90, 297, 110, 299), fill='black')),  # Detached mark.
    (298, lambda d: d.line((0, 299, 199, 299), fill='black')),  # Footer touches the subject.
    (298, lambda d: d.line((75, 299, 124, 299), fill=(225,)*3)),  # Soft floor shadow.
])
def test_near_edge_does_not_imply_clipping(tmp_path, end, decoration):
    layout, asset = portrait(tmp_path, level=246, end=end, decoration=decoration)
    assert studio_measurement(layout, asset) == (layout, None)


@pytest.mark.parametrize('variant', ['collage','overlay','outdoor','natural','different_sides','non_neutral','specific_crop'])
def test_ambiguous_or_out_of_scope_portraits(tmp_path, variant):
    decoration = None
    if variant in ('different_sides','non_neutral'):
        color = (200,)*3 if variant == 'different_sides' else (232,210,202)
        decoration = lambda d: d.rectangle((170, 0, 199, 299), fill=color)
    layout, asset = portrait(tmp_path, level=246, decoration=decoration)
    if variant == 'collage':
        layout['people'] *= 2
    elif variant == 'overlay':
        layout['labels'] = [{'box': {'x': .35, 'y': .93, 'width': .3, 'height': .07}}]
    elif variant == 'outdoor':
        layout['background_kind'] = 'outdoor_snow'
    elif variant == 'natural':
        layout['light_kind'] = 'natural_soft'
    elif variant == 'specific_crop':
        layout['crop'] = 'knee_up'
    assert studio_measurement(layout, asset) == (layout, None)


def test_original_bytes_must_match_binding(tmp_path):
    layout, asset = portrait(tmp_path)
    with pytest.raises(AgentError, match='哈希'):
        studio_measurement(layout, asset | {'sha256': '0'*64})


def test_inference_text_survives_canonical_json_order():
    rows = {name: {'description': name} for name in ('裤子','鞋','帽')}
    assert inference_section(rows) == inference_section(dict(sorted(rows.items())))


def test_distillation_replays_old_batch_and_checks_new_measurements(tmp_path, monkeypatch):
    from test_pipeline_workers import album
    from test_v4_learning import policy
    from visual_style_agent.adapters import Tools
    from visual_style_agent.domain import AgentConfig
    from visual_style_agent.engine import Agent
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.pipeline_collection import collect_handoff, load_collection
    from visual_style_agent.storage import digest
    from visual_style_agent.visual_distill import distill, partition

    save = Image.Image.save
    def save_portrait(frame, path, *args, **kwargs):
        # The collection fixture freezes the resulting pixels and their real digest.
        if path.name == 'image-0-4.png':
            frame.paste((222,)*3, (0, 0, *frame.size))
            ImageDraw.Draw(frame).rectangle((100, 20, 180, frame.height-1), fill='black')
        return save(frame, path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Image.Image, 'save', save_portrait)
        collection = collect_handoff(album(tmp_path), tmp_path)
    data = load_collection(collection)
    held = {row['sha256'] for row in partition(data).values()}
    hashes = list(dict.fromkeys(r['sha256'] for r in data['occurrences'] if r['sha256'] not in held))
    target = file_hash(tmp_path/'image-0-4.png')
    assert target not in hashes[:4]
    old_key = 'measure-v3-' + digest(hashes[:4])
    first = [data['assets'][sha] | {'image_id': f'image-{i}'} for i, sha in enumerate(hashes[:4], 1)]
    config = AgentConfig(execution='mock', model_budget=policy(per_request_input_tokens=100000, per_request_output_tokens=8192))
    agent = Agent(tmp_path/'db')
    job = agent.create(config)
    runtime = PiRuntime(agent.store, job, config, agent.project, Tools(agent.store, job, config))
    old_prompt = '冻结的旧测量说明'
    try:
        runtime.run(old_key, 'visual_measure', {'sources': first, 'instruction': old_prompt})

        def model(key, task, payload):
            if task == 'visual_rules':
                row = payload['evidence'][hashes.index(target)]
                assert (row['crop'], row['background_kind']) == ('lower_edge_cut','light_solid')
                raise RuntimeError('reached rule synthesis')
            assert task == 'visual_measure'
            if payload['sources'] == first:
                assert key == old_key and payload['instruction'] == old_prompt
            else:
                assert key.startswith('measure-v4-') and '双脚' in payload['instruction']
            result = runtime.run(key, task, payload)
            for frame, asset in zip(result['frames'], payload['sources'], strict=True):
                if asset['sha256'] == target:
                    box = {'x': .30, 'y': .05, 'width': .4, 'height': .95}
                    frame['layout'].update(role='worn', crop='full_body', background_kind='pure_white', light_kind='studio_soft',
                                           people=[{'box': box, 'facing': 'front', 'pose': '站立'}], labels=[])
            return result

        with pytest.raises(RuntimeError, match='reached rule synthesis'):
            distill(collection, tmp_path/'out', model, store=agent.store, job=job, rounds=2)
        count = agent.store.db.execute('SELECT count(*) FROM model_calls WHERE job=? AND stage=?',
                                       (job, old_key)).fetchone()[0]
        assert count == 1
        audit = agent.store.get(job, 'visual_studio_measurements', 'current')['changes'][target]
        assert audit['before']['crop'] == 'full_body'
    finally:
        runtime.close()
        agent.close()
