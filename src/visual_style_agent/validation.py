from __future__ import annotations

from pathlib import Path

from PIL import Image

from .domain import AgentError, Comparison, Evaluation, Generated, Observation
from .storage import file_hash


def validate_observation(value: dict, product: dict, visual_inputs: dict | None=None) -> dict:
    result=Observation.model_validate(value).model_dump()
    if result['presentation'] is None:result.pop('presentation')
    else:
        if not visual_inputs:raise AgentError('Presentation needs frozen visual selection')
        from .presentation import validate_frames
        result['presentation']=validate_frames(result['presentation'],visual_inputs)
    known={r['asset_id'] for r in visual_inputs['images']} if visual_inputs else {product['id']}
    cited=result['asset_ids']
    if result["product_id"]!=product["id"] or not set(cited)<=known or len(cited)!=len(set(cited)):
        raise AgentError("Observation cites an unknown product or asset")
    if visual_inputs:
        evidence=result['image_evidence']
        if sorted(row['fact_index'] for row in evidence)!=list(range(len(result['facts']))) or any(not set(row['asset_ids'])<=set(cited) or len(set(row['asset_ids']))!=len(row['asset_ids']) for row in evidence):
            raise AgentError('Every observation fact must cite selected image evidence exactly once')
        if set(cited)!={ident for row in evidence for ident in row['asset_ids']}:
            raise AgentError('Observation asset inventory differs from fact evidence')
    elif result['image_evidence']:
        raise AgentError('Image evidence requires a frozen visual selection')
    else:
        # Preserve legacy observation payloads and their downstream stage/cache identities.
        result.pop('image_evidence')
    if any(not fact.strip() for fact in result["facts"]):
        raise AgentError("Observation facts must not be blank")
    return result


def validate_comparison(value: dict, product: dict, style: dict) -> dict:
    result=Comparison.model_validate(value).model_dump()
    if result["product_id"]!=product["id"]:
        raise AgentError("Comparison product identity mismatch")
    groups=[result[k] for k in ("supported","conflicts","unresolved")]
    flat=[item for group in groups for item in group]
    if len(flat)!=len(set(flat)) or set(flat)!={r["id"] for r in style["rules"]}:
        raise AgentError("Comparison must classify each current rule exactly once")
    return result


def validate_images(value: dict, plan: dict, directory: Path, is_mock: bool) -> dict:
    result=Generated.model_validate(value).model_dump()
    if result["is_mock"]!=is_mock or any(o["is_mock"]!=is_mock for o in result["outputs"]):
        raise AgentError("Image output provenance mismatch")
    if len(result["outputs"])!=plan["count"]:
        raise AgentError("Image output count does not match the plan")
    paths=[]
    try:
        for output in result["outputs"]:
            path=Path(output["path"]).resolve()
            if not path.is_relative_to(directory.resolve()):
                raise AgentError("Image output escaped the operation directory")
            paths.append(path)
            if file_hash(path)!=output["sha256"]:
                raise AgentError("Image output hash mismatch or file changed")
            with Image.open(path) as image:
                if image.format!="PNG" or image.size!=(plan["width"],plan["height"]):
                    raise AgentError("Image output format or dimensions do not match the plan")
                image.verify()
            with Image.open(path) as image:
                image.load()
    except (OSError, ValueError) as error:
        raise AgentError(f"Invalid image output: {error}") from error
    if len(paths)!=len(set(paths)):
        raise AgentError("Duplicate image output paths")
    return result


def validate_evaluation(value: dict, plan: dict, quality_contract: dict | None=None,*,force_evidence: bool=False,allow_planned_crops: bool=False,brief: str='') -> dict:
    result=Evaluation.model_validate(value).model_dump()
    if result['presentation'] is None:result.pop('presentation')
    if quality_contract and (force_evidence or not result['is_mock']):
        from .quality import planned_crop_scope,planned_layout_scope
        crop=planned_crop_scope(plan,quality_contract,brief) if allow_planned_crops else None
        layout_scope=planned_layout_scope(plan,quality_contract)
        expected={(index,aspect) for index in range(plan['count']) for aspect in quality_contract['aspects']}
        actual=[(row['output_index'],row['aspect']) for row in result['checks']]
        if len(actual)!=len(set(actual)) or set(actual)!=expected:
            raise AgentError('Quality checks must cover each output and aspect exactly once')
        views={row['asset_id']:row for row in quality_contract['views']}
        for row in result['checks']:
            target_ids=row['target_asset_ids'];output_ids=row['output_asset_ids']
            if quality_contract['has_target'] and not target_ids and not (layout_scope and row['aspect'] in layout_scope['aspects']):raise AgentError('Quality check needs target evidence')
            if len(set(target_ids))!=len(target_ids) or len(set(output_ids))!=len(output_ids):raise AgentError('Quality evidence repeats IDs')
            if any(ident not in views or views[ident]['role']!='target' for ident in target_ids):raise AgentError('Quality check cites non-target evidence')
            if any(ident not in views or views[ident]['role']!='output' or views[ident]['output_index']!=row['output_index'] for ident in output_ids):
                raise AgentError('Quality check cites another output or unknown image')
            if row['status']=='mismatch' and not row['repair'].strip():raise AgentError('Quality mismatch needs an actionable repair')
            if quality_contract['has_target'] and row['status']=='not_applicable' and (row['aspect'] in {'identity','color','structure','presentation'} or row['aspect'].startswith(('preserve:','detail:'))):
                excluded=crop and row['aspect'] in crop['excluded_preserve_ids']
                occluded=any(word in row['output_observation'].casefold() for word in ('occlud','obscur','遮挡','挡住'))
                if not excluded or occluded:raise AgentError('Visible target identity checks cannot be skipped as not applicable')
        # Free-text prose cannot turn positive checks into failures or vice versa.
        # Defects and uncertainty come only from evidence-bound comparisons.
        findings=[]
        for row in result['checks']:
            if row['status'] not in {'mismatch','uncertain'}:continue
            message=f"{row['aspect']}: {row['target_observation']} → {row['output_observation']}"
            findings.append({'category':'image_slot','severity':'error' if row['status']=='mismatch' else 'warning',
                'message':message,'repair':row['repair'] or '请人工对照原图确认此细节，必要时补充清晰特写。',
                'rule_id':None,'output_index':row['output_index']})
        from .presentation import geometry_findings
        findings.extend(geometry_findings(plan,result.get('presentation'),quality_contract))
        expected_pass=not findings
        if result['passed']!=expected_pass or (not findings and (result['issues'] or result['findings'])):
            raise AgentError('Quality passed/issues contradict the evidence-bound checks; positive summaries are not defects')
        result.update(passed=expected_pass,issues=[row['message'] for row in findings],findings=findings)
    for finding in result["findings"]:
        if finding["rule_id"] is not None and finding["rule_id"] not in plan["rule_ids"]:
            raise AgentError("Evaluation cites an unapplied rule")
        if finding["output_index"] is not None and finding["output_index"]>=plan["count"]:
            raise AgentError("Evaluation cites an unknown output")
    if any(f["severity"] in {"error","hard_failure"} for f in result["findings"]):
        result["passed"]=False
    if not result["passed"] and not result["findings"]:
        if not result["issues"] or any(not issue.strip() for issue in result["issues"]):
            raise AgentError("Failed evaluation must include actionable issues")
        result["findings"]=[{"category":"generation_plan","severity":"error","message":issue,
                             "repair":issue,"rule_id":None,"output_index":None} for issue in result["issues"]]
    return result
