from __future__ import annotations

import json
import base64
from io import BytesIO
import os
import re
import selectors
import subprocess
import time
from uuid import uuid4
from pathlib import Path

from PIL import Image

from .domain import AgentConfig, AgentError, ModelProfile, NeedsInput, TASK_SCHEMAS
from .frozen_platform import FROZEN_ADAPTER, uses_frozen_handoff
from .storage import Store, canonical, digest, file_hash


def output_truncated(response):
    return bool(response and (response['stop_reason']=='length' or
        (response.get('diagnostics') or {}).get('finish_reason')=='length'))


DISTILL_OUTPUT_TASKS={'visual_measure','visual_rules','visual_style_rules','visual_author'}


class PiRuntime:
    """The ONLY model entry point; even mock stages run through the real pi loop."""
    def __init__(self, store: Store, job: str, config: AgentConfig, project: Path, tools):
        self.store, self.job, self.config = store, job, config
        self.project, self.tools = project, tools
        self.process = None
        self.buffer = b""
        self.selector = None
        self.stderr = None

    def start(self):
        if self.process:
            return
        runner = (self.project / self.config.pi_runner).resolve()
        if not runner.is_file():
            raise AgentError("pi runner is missing; run setup first")
        log = self.tools.directory / "pi-stderr.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        self.stderr = log.open("ab")
        self.process = subprocess.Popen(["node", str(runner)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=self.stderr, bufsize=0, cwd=self.project)
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        ready=self.read(time.monotonic()+15)
        if ready.get("type") != "ready" or ready.get("protocol_version") != 1:
            raise AgentError("pi protocol handshake failed")
        self.store.event(self.job, "runtime", "pi_ready", ready)

    def send(self, message):
        self.process.stdin.write((canonical(message)+"\n").encode())
        self.process.stdin.flush()

    def read(self, deadline):
        while b"\n" not in self.buffer:
            self.store.check_cancel(self.job)
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                raise NeedsInput("stage_timeout", "pi stage deadline exceeded")
            if not self.selector.select(min(remaining,.2)):
                continue
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise NeedsInput("pi_process_exit", "pi subprocess exited; inspect pi-stderr.log")
            self.buffer += chunk
            if len(self.buffer) > 8_000_000:
                raise AgentError("Oversized pi protocol record")
        line,self.buffer=self.buffer.split(b"\n",1)
        return json.loads(line)

    def image_inputs(self, task: str, payload: dict):
        if task=='evaluate_set':
            from .image_sets import overview,registered_plan
            plan=registered_plan(self.store,self.job,payload['plan_sha256'])
            request=self.store.job(self.job)['request']
            target={'path':request['target'],'sha256':request['target_hash']}
            if digest(overview(self.store,self.job,plan,target))!=digest(payload):raise AgentError('Set overview differs from frozen tool outputs')
            path=Path(payload['sheet']['path'])
            if file_hash(path)!=payload['sheet']['sha256']:raise AgentError('Set overview pixels changed')
            return ([{'type':'image','data':base64.b64encode(path.read_bytes()).decode(),'mimeType':'image/jpeg'}],
                [{'role':'image_set_overview','preview_sha256':payload['sheet']['sha256'],'bindings':payload['image_bindings']}])
        if self.config.learning_optimization and task=='observe_palette':
            from .learning_optimization import authorize_relook
            authorize_relook(self.store,self.job,self.config,digest(payload),payload)
        if task in {'observe_collection','observe_palette'}:
            if payload.get('source_previews'):
                frames={r['asset_id']:r for r in payload['frames']}
                ids=[r['asset_id'] for r in payload['source_previews']]
                if len(ids)!=len(set(ids)) or set(ids)!=set(frames):raise AgentError('Collection image bindings differ')
                images=[];resources=[]
                for asset in payload['source_previews']:
                    path=Path(asset['path'])
                    if file_hash(path)!=asset['sha256'] or asset['source_sha256']!=frames[asset['asset_id']]['source_sha256']:
                        raise AgentError('Collection source preview changed or belongs to another image')
                    images.append({'type':'image','data':base64.b64encode(path.read_bytes()).decode(),'mimeType':'image/jpeg'})
                    resources.append({'role':'collection_source','asset_id':asset['asset_id'],
                        'source_sha256':asset['source_sha256'],'preview_sha256':asset['sha256']})
                from .collection_design import verify_detail_view
                for view in payload.get('source_crops',[]):
                    if view['asset_id'] not in frames:raise AgentError('Foreign collection detail view')
                    verify_detail_view(view,frames[view['asset_id']])
                    images.append({'type':'image','data':base64.b64encode(Path(view['path']).read_bytes()).decode(),'mimeType':'image/jpeg'})
                    resources.append({'role':'collection_source_detail','asset_id':view['asset_id'],'crop':view['crop'],
                        'source_sha256':view['source_sha256'],'preview_sha256':view['sha256']})
                reference=payload.get('product_reference')
                if reference and reference['asset_id'] not in ids:
                    path=Path(reference['path'])
                    if file_hash(path)!=reference['sha256']:raise AgentError('Collection identity reference changed')
                    images.insert(0,{'type':'image','data':base64.b64encode(path.read_bytes()).decode(),'mimeType':'image/jpeg'})
                    resources.insert(0,{'role':'product_identity_reference','asset_id':reference['asset_id'],
                        'source_sha256':reference['source_sha256'],'preview_sha256':reference['sha256']})
                return images,resources
            asset=payload['contact_sheet'];path=Path(asset['path'])
            if file_hash(path)!=asset['sha256']:raise AgentError('Collection contact sheet changed')
            with Image.open(path) as source:source.verify()
            return ([{'type':'image','data':base64.b64encode(path.read_bytes()).decode(),'mimeType':'image/jpeg'}],
                [{'role':'collection_contact_sheet','preview_sha256':asset['sha256'],
                    'snapshot_sha256':payload['snapshot_sha256'],
                    'frames':[{'asset_id':r['asset_id'],'tile':r['tile']} for r in payload['frames']]}])
        if task=='evaluate' and payload.get('quality_contract'):
            from .quality import contract, view_bytes, comparison_bytes
            frozen=contract(payload.get('target_asset'),payload['outputs'],payload.get('target_analysis',{}).get('preserve'),payload.get('plan',{}).get('presentation'))
            if frozen!=payload['quality_contract']:raise AgentError('Quality image contract changed')
            images=[];resources=[]
            if frozen['has_target']:
                for right in (v for v in frozen['views'] if v['role']=='output'):
                    left=next(v for v in frozen['views'] if v['role']=='target' and v['view']==right['view'])
                    encoded,preview_hash=comparison_bytes(payload['target_asset'],payload['outputs'][right['output_index']],left,right)
                    images.append({'type':'image','data':base64.b64encode(encoded).decode(),'mimeType':'image/jpeg'})
                    resources.append({'role':'comparison','view':right['view'],'output_index':right['output_index'],
                        'left_target_asset_id':left['asset_id'],'right_output_asset_id':right['asset_id'],
                        'target_source_sha256':left['source_sha256'],'output_source_sha256':right['source_sha256'],
                        'preview_sha256':preview_hash})
                return images,resources
            for view in frozen['views']:
                asset=payload['target_asset'] if view['role']=='target' else payload['outputs'][view['output_index']]
                encoded,preview_hash=view_bytes(asset,view)
                images.append({'type':'image','data':base64.b64encode(encoded).decode(),'mimeType':'image/jpeg'})
                resources.append(view | {'preview_sha256':preview_hash})
            return images,resources
        assets=[]
        if task=='visual_measure':
            assets.extend(a | {'role':'observation','asset_id':a['image_id']} for a in payload['sources'])
        if task=='evaluate_style':
            assets.append(payload['reference_asset']|{'role':'style_reference'})
            assets.extend(asset|{'role':'output'} for asset in payload['outputs'])
        if task=="observe":
            product=payload["product"]
            if self.config.learning_images:
                from .learning_inputs import prepare_inputs
                selection,root=prepare_inputs(self.store,self.job,product)
                for row in selection['images']:
                    full=selection.get('view_version')==2
                    assets.append({'path':str(root/row['full_preview' if full else 'preview']),
                        'sha256':row['full_preview_sha256' if full else 'preview_sha256'],
                        **{k:row[k] for k in ['asset_id','product_id','role','source_sha256','crop']},
                        'selected':True,'view':'full' if full else 'detail','source_size':row.get('source_size'),
                        'crop':[0,0,*row['source_size']] if full else row['crop']})
                if selection.get('view_version')==2:
                    assets.extend({'path':str(root/row['preview']),'sha256':row['preview_sha256'],
                        **{k:row[k] for k in ['asset_id','product_id','role','source_sha256','crop']},
                        'selected':True,'view':'detail','source_size':row['source_size']} for row in selection['images']
                        if row['crop']!=[0,0,*row['source_size']])
            else:assets.append({"path":product["asset"],"sha256":product["sha256"],"role":"observation"})
        if task in {"analyze_target","plan","evaluate"}:
            if payload.get("target_asset"):
                assets.append(payload["target_asset"] | {"role":"target"})
            if task in {"plan","evaluate"}:
                references=payload['loaded']['reference_images']
                if task=='plan' and not payload.get('controlled_selection'):references=references[:self.config.planning_reference_count]
                assets.extend(asset | {"role":"reference"} for asset in references)
            if task=="plan" and payload.get("repair_context"):
                assets.extend(asset | {"role":"previous_output"} for asset in payload["repair_context"]["outputs"])
            if task=="evaluate":
                assets.extend(asset | {"role":"output"} for asset in payload["outputs"])
        images=[];resources=[]
        for asset in assets:
            path=Path(asset["path"])
            if file_hash(path)!=asset["sha256"]:
                raise AgentError("Visual input hash mismatch")
            if asset.get('selected'):encoded=path.read_bytes()
            else:
                with Image.open(path) as source:
                    image=source.convert("RGB");image.thumbnail((1024,1024))
                    data=BytesIO();image.save(data,format="JPEG",quality=85)
                encoded=data.getvalue()
            images.append({"type":"image","data":base64.b64encode(encoded).decode(),"mimeType":"image/jpeg"})
            resources.append(({'asset_id':asset['asset_id']} if task=='visual_measure' else {}) | {"role":asset["role"],"source_sha256":asset.get('source_sha256',asset['sha256']),"preview_sha256":asset['sha256'] if asset.get('selected') else digest(images[-1])} | ({k:asset[k] for k in ['asset_id','product_id','crop','view','source_size']} if asset.get('selected') else {}))
        return images,resources

    def run(self, key: str, task: str, payload: dict) -> dict:
        owner=getattr(self.tools,'pipeline_owner',None)
        if owner:
            from .pipeline_workers import authorize
            authorize(self.store,self.job,owner,task)
        profile=self.profile(task)
        policy=self.store.get(self.job,'model_execution_recovery','current')
        previous=self.store.db.execute('SELECT status FROM stages WHERE job=? AND key=?',(self.job,key)).fetchone()
        # Completed stages retain their original identities and cached evidence.
        # A recovery uses a new durable stage identity, never overwrites an
        # uncertain original request, and keeps the original run/ledger caps.
        if previous and previous['status']=='succeeded':policy=None
        elif policy:
            for revision in range(policy['revision'],0,-1):
                saved=self.store.db.execute('SELECT status FROM stages WHERE job=? AND key=?',(self.job,f'{key}-execution-{revision}')).fetchone()
                if saved and saved['status']=='succeeded':
                    policy=self.store.get(self.job,'model_execution_recovery',str(revision)) or (policy if policy['revision']==revision else None)
                    if not policy:raise AgentError('Completed recovery stage lost its frozen policy')
                    break
        actual_key=f"{key}-execution-{policy['revision']}" if policy else key
        replacement=self.store.get(self.job,'model_text_replacement','current')
        if (replacement and profile is self.config.text_model and not (previous and previous['status']=='succeeded')
                and (task not in {'synthesize','author'} or payload.get('optimization_chunk'))):
            if replacement['version']!=1 or replacement['original_model']!=profile.model_id:
                raise AgentError('Frozen text replacement differs from the original model')
            actual_key+='-text-replacement-v1'
            profile=ModelProfile.model_validate(replacement['profile'])
        with self.store.node(self.job,actual_key,"model",payload,task=task,model_id=profile.model_id) as node:
            try:
                if self.config.learning_optimization:
                    from .learning_optimization import run,assert_training_isolation
                    if task not in {'evaluate','evaluate_style','evaluate_set','generate','plan','plan_set','analyze_target'}:assert_training_isolation(self.config,payload)
                    result=run(self,actual_key,task,payload)
                else:result=self._run(actual_key,task,payload,execution_policy=policy)
            except BaseException:
                from .model_audit import mark_unknown
                mark_unknown(self.store,self.job,actual_key)
                raise
            node.result=result
            return result

    def profile(self,task):
        if self.config.text_model:
            if self.config.learning_optimization and task=='organize_collection':return self.config.text_model
            return self.config.vision_model if task in {"visual_measure","observe","observe_collection","observe_palette","organize_collection","analyze_target","plan","evaluate","evaluate_style","evaluate_set"} else self.config.text_model
        return self.config

    def _visual_feedback(self,key,input_hash,call_id,error,previous):
        from .model_audit import record
        pending=self.store.get(self.job,'model_validation_feedback',key)
        if pending and pending.get('source_call')==call_id:return
        details=getattr(error,'errors',lambda:[])()
        message='；'.join('.'.join(map(str,e['loc']))+' '+e['msg'] for e in details) if details else str(error)
        feedback={'error':message[:2000]+'。核对上述字段，返回符合 schema 的紧凑 JSON。','previous_result':previous}
        with self.store.transaction():
            if pending:record(self.store,self.job,'model_validation_feedback_history',digest(pending),pending)
            record(self.store,self.job,'model_validation_feedback',key,{'input_hash':input_hash,
                   'source_call':call_id,'status':'pending','feedback':feedback})

    def _paid_collection_response(self,key,payload,input_hash,model,task='observe_collection'):
        stage=self.store.db.execute('SELECT input_hash FROM stages WHERE job=? AND key=?',(self.job,key)).fetchone()
        call=self.store.db.execute('SELECT * FROM model_calls WHERE job=? AND stage=? ORDER BY rowid DESC LIMIT 1',(self.job,key)).fetchone()
        saved=self.store.get(self.job,'provider_responses',call['id']) if call else None
        retry=self.store.get(self.job,'model_output_headroom',key,{})
        if call and retry.get('source_call_id')==call['id']:return None
        if not (stage and stage['input_hash']==input_hash and call and call['status']=='settled' and call['receipt']
            and saved and saved['stage']==key and saved['model']==model and saved['stop_reason']=='stop'):return None
        if task in {'observe_collection','observe_palette'}:
            evidence=payload.get('source_previews') or [payload['contact_sheet']]
            evidence=evidence+payload.get('source_crops',[])
            if payload.get('product_reference'):evidence=evidence+[payload['product_reference']]
            if any(file_hash(Path(a['path']))!=a['sha256'] for a in evidence):raise AgentError('Paid collection evidence changed')
            from .collection_design import verify_detail_view
            for view in payload.get('source_crops',[]):verify_detail_view(view,next(f for f in payload['frames'] if f['asset_id']==view['asset_id']))
        try:previous_result=json.loads(saved['text'])
        except ValueError as error:
            if task in DISTILL_OUTPUT_TASKS:
                self._visual_feedback(key,input_hash,call['id'],error,saved['text'])
            return None
        if task in {'evaluate','observe','observe_collection'} and self.config.learning_optimization:
            from .learning_optimization import local_repair
            repaired,repairs,failed=local_repair(task,previous_result,payload)
            if repairs and not failed:
                previous_result=repaired
                self.store.put(self.job,'paid_response_normalizations',call['id'],{'response_sha256':digest(saved),'repairs':repairs})
        try:result=self.validate_result(task,previous_result,payload)
        except (AgentError,ValueError) as error:
            pending=self.store.get(self.job,'model_validation_feedback',key)
            if task=='evaluate' and self.config.image_set_version and pending and pending['status']=='pending' and pending['input_hash']==input_hash and pending['feedback']['error']!=str(error)[:1000]:
                from .model_audit import record
                record(self.store,self.job,'model_validation_feedback_history',digest(pending),pending)
                feedback=pending['feedback']|{'error':str(error)[:1000]}
                self.store.put(self.job,'model_validation_feedback',key,pending|{'feedback':feedback})
                self.store.event(self.job,key,'paid_quality_validation_refreshed',{'call_id':call['id'],'error':str(error)[:1000]})
            if task in DISTILL_OUTPUT_TASKS:
                self._visual_feedback(key,input_hash,call['id'],error,previous_result)
            if task=='evaluate_style' and not self.store.get(self.job,'model_validation_feedback',key):
                feedback={'error':str(error)[:1000],'previous_result':previous_result}
                self.store.put(self.job,'model_validation_feedback',key,{'input_hash':input_hash,'status':'pending','feedback':feedback})
                self.store.event(self.job,key,'model_validation_retry',{'error':str(error)[:1000],'recovered_paid_response':call['id']})
            return None
        if result['is_mock']!=(self.config.execution=='mock'):raise AgentError('Collection response provenance mismatch')
        self.store.stage_done(self.job,key,result)
        self.store.event(self.job,key,'collection_paid_response_recovered',{'call_id':call['id'],'response_hash':digest(saved),'input_hash':input_hash})
        return result

    def validate_result(self,task,result,payload):
        if task=='visual_measure' and (payload.get('product_view_review') or payload.get('enum_review')):
            from .visual_measure_review import ProductViewReview, EnumReview
            if payload.get('enum_review'):
                review=EnumReview.model_validate(result)
                schema=self.store.get(self.job,'visual_enum_reviews',payload['enum_review'])['schema']
                values=review.value if isinstance(review.value,list) else [review.value]
                if isinstance(review.value,list)!=(schema['type']=='array') or any(v not in schema.get('items',schema)['enum'] for v in values):
                    raise AgentError('单图复核未返回该字段允许的枚举值')
            else:review=ProductViewReview.model_validate(result)
            if review.image_id!=payload['sources'][0]['image_id']:raise AgentError('复核结果指向其他原图')
            return review.model_dump()
        compiler_chunk=task=='synthesize' and payload.get('optimization_chunk')
        if compiler_chunk and isinstance(result,dict):
            declarations=[name for name in ('missing_dimensions','missing_layers') if name not in result]
            rows=result.get('rules',[])
            if isinstance(rows,list):
                declarations += [f'rules[{i}].{field}' for i,row in enumerate(rows) if isinstance(row,dict)
                                 for field in ('dimension','layer') if field not in row]
            if declarations:raise NeedsInput('learning_incomplete','Missing coverage fields: '+', '.join(declarations))
        result=TASK_SCHEMAS[task].model_validate(result).model_dump()
        if task=='plan_set':
            from .image_sets import validate_main_plan,validate_plan
            from .skills import load_skill
            artifact=self.store.get(self.job,'skill_artifacts',payload['skill_hash'])
            if not artifact:raise AgentError('Set plan uses an unregistered fixed skill')
            loaded=load_skill(artifact)
            if payload.get('album_mode'):
                from .skill_albums import album_skill
                loaded=album_skill(loaded)
            if payload.get('main_slots_version')==1:return validate_main_plan(result,loaded,payload['sequence'],allow_blocked=bool(payload.get('album_mode')))
            return validate_plan(result,loaded,payload.get('occurrence_ids'))
        if task=='evaluate_set':
            from .image_sets import validate_group
            return validate_group(result,payload)
        if task=='patch_style':
            from .learning_quality import apply_patch
            if payload.get('consolidation_groups'):
                from .store_skill_quality import validate_group_patch
                validate_group_patch(result,payload['feedback_items'],payload['consolidation_groups'])
            apply_patch(payload['style'],result,[{'id':i} for i in payload['style']['support_products']],payload['feedback_items'])
            return result
        if task=='refine_style':
            from .learning_refinement import apply_delta,apply_reference_delta,normalize_delta_evidence
            summaries={d['product_id']:d for d in payload.get('collections',[])}
            designs=[d for d in self.store.records(self.job,'collection_designs') if d['product']['id'] in summaries
                and summaries[d['product']['id']]=={'product_id':d['product']['id'],'counts':d['counts'],
                    'variants':d.get('variants',[]),'variant_relationships':d.get('variant_relationships')}]
            raw_hash=digest(result)
            if self.store.get(self.job,'pilot_rule_evidence_retry','current') and payload.get('compilation_contract',{}).get('purpose')=='round_style_delta':
                # apply_delta below validates the literal product IDs, including on paid response replay.
                aliases={}
            else:
                result,aliases=normalize_delta_evidence(result,payload['observations'],designs)
            products=[{'id':o['product_id']} for o in payload['observations']]
            apply_delta(payload['style'],result,products)
            if payload.get('compilation_contract',{}).get('purpose')=='round_style_delta':
                apply_reference_delta(payload['style'],result,products,payload['comparison'])
            if aliases:self.store.put(self.job,'learning_evidence_aliases',raw_hash,{'response_sha256':raw_hash,
                'aliases':aliases,'normalized_sha256':digest(result)})
            return result
        if task=='observe_palette':
            from .collection_design import validate_palette
            return validate_palette(result,payload)
        if task in {'observe_collection','observe_palette'}:
            from .collection_design import conservative_sharing,validate_collection_observation
            return validate_collection_observation(conservative_sharing(result,payload),payload)
        if task=='organize_collection':
            from .collection_design import conservative_structure,validate_collection_structure
            return validate_collection_structure(conservative_structure(result,payload['design']),payload['design'])
        if result.get('presentation') is None:result.pop('presentation',None)
        if task=='observe':
            from .validation import validate_observation
            if payload.get('presentation_contract') and result.get('presentation') is None:
                raise AgentError('Observation must include garment occupancy, model placement and label layout for every preview')
            return validate_observation(result,payload['product'],payload.get('visual_inputs'))
        if task=='compare':
            from .validation import validate_comparison
            return validate_comparison(result,{'id':payload['observation']['product_id']},payload['style'])
        if task=='plan':
            if payload.get('presentation_contract'):
                from .presentation import validate_plan
                result['presentation']=validate_plan(result.get('presentation'),payload['loaded']['presentation'],payload['presentation_contract']['label_content'])
                if payload.get('controlled_selection') and result['presentation']!=payload['controlled_selection']['presentation']:
                    raise AgentError('Planner changed the user-frozen presentation')
            elif result.get('presentation') is not None:
                raise AgentError('Legacy package cannot claim a measured presentation template')
            elif result.get('presentation') is None:result.pop('presentation',None)
        if task in {'initialize','revise','synthesize'}:
            from .skills import validate_style
            if task=='synthesize' and payload.get('optimization_chunk'):
                if any(r['dimension']!=payload['optimization_chunk'] for r in result['rules']):
                    raise AgentError('Compiler chunk returned another dimension')
                expected={'missing_dimensions':sorted({'product','lighting','layout','detail','outfit'}-{r['dimension'] for r in result['rules']}),
                          'missing_layers':sorted({'brand_visual','category','task_recipe'}-{r['layer'] for r in result['rules']})}
                mismatches=[f'{name} must be {values}' for name,values in expected.items() if set(result[name])!=set(values)]
                if mismatches:raise NeedsInput('learning_incomplete','Incomplete coverage declaration: '+', '.join(mismatches))
            ids=set(payload['style']['support_products']) if 'style' in payload else {payload['observation']['product_id']}
            if task=='revise':ids.add(payload['comparison']['product_id'])
            assets={row['asset_id'] for ident in ids for row in (self.store.get(self.job,'visual_inputs',ident) or {}).get('images',[])}
            return validate_style(result,[{'id':ident} for ident in ids],assets)
        if task=='evaluate' and payload.get('quality_contract'):
            from .validation import validate_evaluation
            value=validate_evaluation(result,payload['plan'],payload['quality_contract'],allow_planned_crops=bool(self.config.image_set_version),brief=payload.get('brief',''))
            if self.config.image_set_version:
                from .quality import planned_crop_scope,planned_layout_scope
                crop=planned_crop_scope(payload['plan'],payload['quality_contract'],payload.get('brief',''))
                layout_scope=planned_layout_scope(payload['plan'],payload['quality_contract'])
                if crop:
                    from .model_audit import record
                    record(self.store,self.job,'quality_scope_receipts',digest(payload),{'scope':crop,'evaluation_sha256':digest(value),'passed':value['passed']})
                if layout_scope:
                    from .model_audit import record
                    record(self.store,self.job,'quality_layout_scope_receipts',digest({'payload':payload,'scope_version':2}),{'scope':layout_scope,'evaluation_sha256':digest(value),'passed':value['passed']})
            return value
        if task=='evaluate_style':
            dimensions=[r['dimension'] for r in result['findings']]
            if len(dimensions)!=len(set(dimensions)) or set(dimensions)!=set(payload['style_card']['weights']):raise AgentError('Style observations must cover exactly the frozen scorecard: expected '+', '.join(payload['style_card']['weights'])+'; received '+', '.join(dimensions))
            if any(r['status']=='mismatch' and not r['repair'].strip() for r in result['findings']):raise AgentError('Style mismatch requires a repair')
        if task=='author' and payload.get('compilation_contract'):
            ids={t['asset_id'] for t in payload['templates']};rules={r['id'] for r in payload['style']['rules']}
            recipes=result['recipes'];names=[r.get('id') for r in recipes]
            if not recipes or len(names)!=len(set(names)) or any(not name for name in names):raise AgentError('Author recipes need unique IDs')
            for recipe in recipes:
                required={'name','substyle','image_role','rule_ids','source_asset_id','applicability','exclusions','fixed_relationships','variables','prompt'}
                if not required<=set(recipe) or any(not recipe[k] for k in required) or recipe['source_asset_id'] not in ids or not set(recipe['rule_ids'])<=rules:
                    raise AgentError('Author recipe must bind a real template, known rules and complete reusable fields')
        return result

    def _run(self, key: str, task: str, payload: dict, validation_feedback: dict | None=None,execution_policy=None) -> dict:
        self.store.check_cancel(self.job)
        if self.config.learning_only and task in {"analyze_target","plan","plan_set","generate","evaluate","evaluate_style","evaluate_set"}:raise AgentError("Learning-only forbids production stages")
        frozen_learning=self.config.learning_only and self.config.platform_adapter==FROZEN_ADAPTER
        original_profile=self.profile(task);profile=original_profile
        replacement=key.endswith('-text-replacement-v1') and original_profile is self.config.text_model
        if replacement:
            policy=self.store.get(self.job,'model_text_replacement','current')
            if not policy or policy['profile']!=self.config.vision_model.model_dump():
                raise AgentError('Replacement model differs from the frozen priced profile')
            profile=ModelProfile.model_validate(policy['profile'])
            profile=profile.model_copy(update={'provider_options':profile.provider_options|{'stream':True}})
        compact=task=='refine_style' or task in {'synthesize','author'} and (bool(self.config.learning_optimization) or self.config.learning_compilation_version==1 or bool(execution_policy and execution_policy['revision']==3))
        timeout=self.config.limits.timeout_seconds
        if execution_policy:
            if execution_policy.get('version')!=1 or execution_policy.get('revision') not in {1,2,3}:raise AgentError('Unsupported model execution recovery')
            timeout=execution_policy['timeout_seconds']
            if type(timeout) is not int or not self.config.limits.timeout_seconds<=timeout<=600:raise AgentError('Invalid recovery deadline')
            options=dict(profile.provider_options)
            options.update(stream=True,timeout_ms=(timeout-5)*1000)
            if self.config.text_model and original_profile is self.config.text_model:
                options['max_tokens']=min(options.get('max_tokens',4096),4096 if task in {'choose','compare'} else 16384 if execution_policy['revision']>=2 else 12288)
                if (task in {'choose','compare'} or execution_policy['revision']>=2) and profile.model_id=='glm-5.3':options['reasoning_effort']='low'
            profile=profile.model_copy(update={'provider_options':options})
        if compact:
            options=dict(profile.provider_options)
            options.update(stream=True,timeout_ms=(timeout-5)*1000,max_tokens=min(options.get('max_tokens',4096),16384))
            if profile.model_id=='glm-5.3':options['reasoning_effort']='low'
            profile=profile.model_copy(update={'provider_options':options})
        stage_settings=None
        if self.config.learning_optimization:
            from .learning_optimization import settings
            stage_settings=settings(self.config,task)
            if task=='visual_measure' and payload.get('sources') and not (payload.get('enum_review') or payload.get('product_view_review')):
                policy=self.store.get(self.job,'measurement_output_policy','current',{})
                if policy.get('new_batch_max_tokens') and key not in policy['started_stages']:
                    requested=policy['new_batch_max_tokens']
                    wire_limit=profile.provider_options.get('max_tokens') or stage_settings.max_tokens
                    budget=self.config.model_budget
                    limit=min(requested,wire_limit,(budget.per_request_output_tokens if budget else None) or wire_limit)
                    stage_settings=stage_settings.model_copy(update={'max_tokens':limit})
            options=dict(profile.provider_options);options['max_tokens']=stage_settings.max_tokens
            if profile.model_id=='glm-5.3' and stage_settings.reasoning_effort:options['reasoning_effort']=stage_settings.reasoning_effort
            profile=profile.model_copy(update={'provider_options':options})
        from .learning_optimization import response_schema
        store_rules=(self.store.job(self.job)['request'].get('store_skill_renderer_version')==2 or
                     task=='visual_style_rules' or task=='patch_style' and key.startswith('visual-standard-'))
        if self.config.learning_optimization and not store_rules:
            wire_schema=response_schema(task)
        else:
            wire_schema=response_schema(task,store_rules=store_rules,optimized=bool(self.config.learning_optimization))
        if task=='visual_measure' and key.startswith('measure-v3-'):
            wire_schema['$defs']['Layout']['properties']['crop']['enum'].remove('lower_edge_cut')
        if task=='visual_author' and 'measured_scenes' not in payload:
            wire_schema['properties'].pop('scene_adaptation',None)
        if task=='visual_load' and 'test_products' not in payload:
            wire_schema['properties'].pop('scene_plans',None)
        if task=='visual_cards':
            fields=payload['fields']
            wire_schema['properties']['cards']={'type':'object','required':list(fields),'additionalProperties':False,
                'properties':{ref:{'type':'object','required':names,'additionalProperties':False,
                    'properties':{k:{'type':'string','minLength':1,'maxLength':60} for k in names}} for ref,names in fields.items()}}
        if task=='visual_inference':
            choices=wire_schema['$defs']['CategoryInference']['properties']['applicable_rule_ids']['items']
            choices['enum']=list(payload['rule_summaries'])
        field_review=task=='visual_measure' and bool(payload.get('product_view_review') or payload.get('enum_review'))
        if field_review:
            from .visual_measure_review import ProductViewReview, EnumReview
            enum_call=payload.get('enum_review')
            review=self.store.get(self.job,'visual_enum_reviews',enum_call,{}) if enum_call else self.store.get(self.job,'visual_view_review','current',{})
            if (key!=review.get('review_stage') or (enum_call or payload['product_view_review'])!=review.get('call')
                    or [(s['image_id'],s['sha256']) for s in payload['sources']]!=[(review['image_id'],review['image_hash'])]):
                raise AgentError('单字段调用与已授权的原图不一致')
            if enum_call:
                wire_schema=EnumReview.model_json_schema()
                wire_schema['properties']['value']=review['schema']
            else:wire_schema=ProductViewReview.model_json_schema()
            profile=profile.model_copy(update={'provider_options':profile.provider_options | {'max_tokens':min(512,profile.provider_options['max_tokens'])}})
        if stage_settings and stage_settings.structured_output=='json_schema':
            options=dict(profile.provider_options);options['response_format']={'type':'json_schema','json_schema':{'name':task,'schema':wire_schema}}
            profile=profile.model_copy(update={'provider_options':options})
        if (task.startswith('visual_') or task=='patch_style' and key.startswith('visual-standard-')) and profile.model_id=='glm-5.3':
            options={'response_format':{'type':'json_object'},**profile.provider_options,'temperature':0.1}
            profile=profile.model_copy(update={'provider_options':options})
        from .model_budget import ModelLedger
        ledger=ModelLedger(self.store)
        if task=='observe' and self.config.learning_images:
            from .learning_inputs import prepare_inputs
            selection,_=prepare_inputs(self.store,self.job,payload['product'])
            payload=payload | {'visual_inputs':selection,'focus':payload.get('focus','design_presentation')}
            if self.store.job(self.job)['config'].get('presentation_learning_version'):
                version=2 if selection.get('view_version')==2 else 1
                payload=payload | {'presentation_contract':{'version':version,'coordinates':
                    'full source normalized 0..1; detail crops are auxiliary only' if version==2 else 'selected preview normalized 0..1; not full source image'}}
        if task=='plan' and payload.get('loaded',{}).get('presentation'):
            labels=[r['text'] for r in payload['controlled_selection']['presentation']['labels']] if payload.get('controlled_selection') else self.config.label_content
            payload=payload | {'presentation_contract':{'version':1,'label_content':labels}}
        identity={"task":task,"payload":payload,"model":profile.model_id,
                  "provider":profile.provider_module,"execution":self.config.execution,"workflow_version":4}
        if execution_policy:identity['execution_recovery']=digest(execution_policy)
        if self.config.learning_optimization:
            identity['learning_optimization']=digest(self.config.learning_optimization.model_dump(exclude={'budgets','unknown_settlement','forecast'}))
            contract=wire_schema
            compiled=self.store.db.execute("SELECT id FROM model_calls WHERE job=? AND stage=? AND status='settled' ORDER BY rowid LIMIT 1",(self.job,key)).fetchone() if self.store.db.execute("SELECT 1 FROM stages WHERE job=? AND key=? AND status='succeeded'",(self.job,key)).fetchone() else None
            if compiled:
                frozen_schema=(self.store.get(self.job,'model_request_inputs',compiled[0]) or {}).get('response_schema')
                if frozen_schema and frozen_schema==contract:frozen_schema=None
                old_schema=json.loads(json.dumps(contract))
                old_label=old_schema.get('$defs',{}).get('LabelLayout',{}).get('properties',{})
                old_label.pop('font_style',None)
                if frozen_schema==old_schema:contract=old_schema
            identity['production_schema']=digest(contract)
            identity['production_prompt']=file_hash(self.project/'services/pi-runner/stage-contract.mjs')
        model_payload=payload
        if task=='patch_style' and key.startswith('visual-standard-'):
            items=payload['feedback_items']
            if items and all(i.get('rule_ids') for i in items):
                selected={ident for item in items for ident in item['rule_ids']}
                model_payload=payload | {'style':payload['style'] | {
                    'rules':[r for r in payload['style']['rules'] if r['id'] in selected]}}
                identity['repair_projection']='affected_rules_v1'
        if compact:
            from .learning_compilation import compilation_context
            model_payload=payload if payload.get('compilation_contract') else compilation_context(self.store,self.job,task,payload)
            identity['learning_compilation_context']=digest(model_payload)
            identity['response_protocol']=2
        if task in {'plan','evaluate'} and 'learning_evidence' in payload.get('loaded',{}):
            # Production needs the accepted rules and actual images, not a second
            # copy of every historical learning/repair observation and comparison.
            model_payload=payload | {'loaded':{k:v for k,v in payload['loaded'].items() if k!='learning_evidence'}}
            identity['context_projection']='accepted_skill_without_learning_history_v1'
        if payload.get('quality_contract'):identity['quality_contract_version']=payload['quality_contract']['version']
        if task=='evaluate' and payload.get('quality_contract'):
            # Prior model observations/plans are hypotheses, not pixel evidence.
            # In the real regression, a stale "two buttons" fact primed QA to
            # repeat it even though the generated image showed three.
            rules=payload['loaded']['style']['rules']
            model_payload=model_payload | {
                'target_analysis':{'preserve':payload.get('target_analysis',{}).get('preserve',[]),
                                   'uncertain':payload.get('target_analysis',{}).get('uncertain',[])},
                'loaded':{'sha256':payload['loaded']['sha256'],
                          'style':{'rules':[r for r in rules if r['id'] in payload['plan']['rule_ids']]}},
                'plan':{k:payload['plan'][k] for k in ('width','height','count','rule_ids','presentation') if k in payload['plan']}}
            identity['quality_context']='independent_pixels_v1'
            if self.config.image_set_version:
                first=self.store.db.execute('SELECT id FROM model_calls WHERE job=? AND stage=? ORDER BY rowid LIMIT 1',(self.job,key)).fetchone()
                prior=self.store.get(self.job,'model_request_inputs',first['id']) if first else None
                if not first or (prior or {}).get('payload',{}).get('target_product_policy',{}).get('version')==1:
                    from .quality import product_evaluation_context
                    labels=payload.get('album_overlay_copy',self.config.label_content)
                    model_payload=product_evaluation_context(model_payload,labels)
                    identity['quality_context']='independent_target_product_v2';identity['quality_approved_labels']=labels
        if profile.provider_module and task in {'plan','evaluate','evaluate_style'}:identity['tool_policy']='self_contained_production_v1'
        if payload.get('controlled_selection') or payload.get('controlled_selection_hash'):identity['tool_policy']='controlled_self_contained_v1'
        if task=='observe' and payload.get('presentation_contract',{}).get('version')==2:
            identity['tool_policy']='full_frame_observation_self_contained_v2'
        if task=='plan':identity['planning_reference_count']=self.config.planning_reference_count
        if profile.provider_options:identity["provider_options"]=profile.provider_options
        if self.config.text_model:identity["model_role"]="vision" if original_profile is self.config.vision_model else "text"
        if task=='observe_collection':
            # Recover the initial fully paid response only under its exact original
            # identity. Unsafe sharing claims become uncertainties, not accepted facts.
            recovered=self._paid_collection_response(key,payload,digest(identity),profile.model_id,task)
            if recovered is not None:return recovered
            bound=1024 if payload.get('source_previews') and len(payload['source_previews'])==1 and not payload.get('carousel_layout_assets') else 4096
            options=dict(profile.provider_options);options['max_tokens']=min(options.get('max_tokens',4096),bound)
            profile=profile.model_copy(update={'provider_options':options})
            identity['provider_options']=options;identity['collection_context_projection']=3 if payload.get('product_reference') else 2 if payload.get('source_previews') else 1
            model_payload={k:payload[k] for k in ('snapshot_sha256','product_id')}|{
                'frames':[{k:r[k] for k in ('asset_id','source_role','tile')} for r in payload['frames']]}
            if payload.get('carousel_layout_assets'):model_payload['carousel_layout_assets']=payload['carousel_layout_assets']
            if payload.get('source_previews'):
                model_payload['frames']=[{k:r[k] for k in ('asset_id','source_role')} for r in payload['frames']]
                model_payload['image_binding']='Each image resource independently names its source asset_id; never infer IDs by counting contact-sheet tiles.'
            if payload.get('product_reference'):
                model_payload['product_reference_asset_id']=payload['product_reference']['asset_id']
                model_payload['product_identity']=payload['product_identity']
        # Palette tasks retain their original full payload (including cohort and
        # quality_focus) so paid responses keep the same frozen input identity.
        if task=='organize_collection':
            cap=8192 if payload.get('design',{}).get('palette') else 4096
            if stage_settings and stage_settings.max_tokens>8000:cap=stage_settings.max_tokens
            options=dict(profile.provider_options);options['max_tokens']=min(options.get('max_tokens',4096),cap)
            profile=profile.model_copy(update={'provider_options':options})
            identity['provider_options']=options;identity['collection_structure_projection']=3 if payload.get('design',{}).get('palette') else 2
            design=payload['design']
            model_payload={'design_sha256':design['sha256'],'colors':list(design['color_appearances']),
                'sequence':[{k:r[k] for k in ('occurrence_id','asset_id','source_role')} for r in design['sequence']],
                'frames':[{k:f[k] for k in ('asset_id','role','colors','scene','evidence','is_color_card','product_scope') if k in f} for f in design['frames']]}
            if design.get('palette'):model_payload['confirmed_palette']=design['palette']['variants']
        validation_payload=model_payload if model_payload.get('compilation_contract') else payload
        input_hash=digest(identity)
        if task=='patch_style' and payload.get('consolidation_groups') and stage_settings:
            stage=self.store.db.execute('SELECT input_hash,status FROM stages WHERE job=? AND key=?',(self.job,key)).fetchone()
            latest=self.store.db.execute('SELECT id,status,receipt FROM model_calls WHERE job=? AND stage=? ORDER BY rowid DESC LIMIT 1',(self.job,key)).fetchone()
            if stage and stage['input_hash']==input_hash and stage['status']!='succeeded' and latest and latest['status']=='settled' and latest['receipt']:
                details=self.store.get(self.job,'model_call_details',latest['id'],{})
                saved=self.store.get(self.job,'provider_responses',latest['id'],{})
                if (details.get('attempt',0)>stage_settings.max_retries and saved.get('model')==profile.model_id
                        and saved.get('stage')==key and saved.get('stop_reason')=='stop' and details.get('validation_error','').startswith('Consolidation ')):
                    # Revalidate the last paid proposal. A rejected group edit is
                    # handled by the caller's remaining quality-repair rounds.
                    self.validate_result(task,json.loads(saved['text']),payload)
            if '-autofix-' in key:
                for choice in wire_schema['$defs']['RulePatch']['properties']['field'].get('anyOf',[]):
                    if 'enum' in choice:choice['enum']=['instruction','exceptions','evidence','params']
        compact_visual_retry=False
        visual_retry_parent=None
        if task.startswith('visual_'):
            if task=='visual_measure':
                model_payload = {k:v for k,v in payload.items() if k!='sources'} | {'images':[{'image_id':a['image_id'],'size':a['size']} for a in payload['sources']]}
            existing = self.store.db.execute('SELECT id,status,receipt FROM model_calls WHERE job=? AND stage=? ORDER BY rowid DESC LIMIT 1',(self.job,key)).fetchone()
            if task=='visual_measure' and not field_review and (not existing or self.store.get(self.job,'visual_measure_recovery','current')):
                label_schema=TASK_SCHEMAS[task].model_json_schema()['$defs']['LayoutLabel']['properties']
                model_payload=model_payload | {'output_format':'按原图顺序返回紧凑单行 JSON。描述用短词组，完整记录可见叠加元素。'
                    '标签 kind 只能从 '+', '.join(label_schema['kind']['enum'])+' 中选择，层级 hierarchy 单独从 '+
                    ', '.join(label_schema['hierarchy']['enum'])+' 中选择。图位用途另填 layout.role。product_views 仅列可见成衣朝向 '
                    'front、side、back，无法判定朝向时填 []。'}
            if existing and not self.store.cached_stage(self.job,key,input_hash):
                recovered=self._paid_collection_response(key,payload,input_hash,profile.model_id,task)
                if recovered is not None:return recovered
                if field_review:raise NeedsInput('single_view_review_failed','单图视角复核已提交，无法重放有效结果')
                saved=self.store.get(self.job,'provider_responses',existing['id'],{})
                stage=self.store.db.execute('SELECT input_hash FROM stages WHERE job=? AND key=?',(self.job,key)).fetchone()
                lost=self.store.get(self.job,'visual_missing_response_retry',existing['id'],{}) if existing['status']=='written_off' else {}
                if (task=='visual_measure' and lost and stage and stage[0]==input_hash==lost['input_hash']
                        and lost['stage']==key and lost['model']==profile.model_id and not saved and not existing['receipt']
                        and self.store.get(self.job,'model_manual_reconciliations',existing['id'],{}).get('basis')=='reserved'):
                    visual_retry_parent=existing['id']
                    compact_visual_retry=True
                    profile=profile.model_copy(update={'provider_options':profile.provider_options | {'max_tokens':lost['output_tokens']}})
                    validation_feedback={'error':'前次调用没有可复用的结果。请重新对照这组原图并按完整 schema 返回紧凑 JSON。','previous_result':None}
                elif (existing['status']=='settled' and existing['receipt'] and stage and stage[0]==input_hash
                        and saved.get('model')==profile.model_id and saved.get('stage')==key):
                    details=self.store.get(self.job,'model_call_details',existing['id'],{})
                    attempt=details.get('attempt',0)
                    review=self.store.get(self.job,'visual_view_review','current',{}) if task=='visual_measure' else {}
                    if task=='visual_measure' and attempt==3 and review.get('call')!=existing['id']:
                        from .visual_measure_review import enum_review_grant
                        review=enum_review_grant(self.store,self.job,key,existing['id']) or {}
                    if review.get('stage')==key and review['call']==existing['id']:
                        from .visual_measure_review import apply_view_review
                        return apply_view_review(self,review,payload,input_hash,saved)
                    headroom=self.store.get(self.job,'visual_output_retry','current') if task=='visual_measure' else None
                    if (headroom and headroom['model']==profile.model_id and 1<=attempt<headroom['max_calls']
                            and (output_truncated(saved) or details.get('max_tokens')==headroom['output_tokens'])):
                        visual_retry_parent=existing['id']
                        profile=profile.model_copy(update={'provider_options':profile.provider_options | {'max_tokens':headroom['output_tokens']}})
                    if output_truncated(saved):
                        if not stage_settings or (not visual_retry_parent and not 1<=attempt<=stage_settings.max_retries):
                            raise NeedsInput('model_output_truncated','供应商确认输出达到上限，已停止本图组')
                        compact_visual_retry=True
                        validation_feedback={'error':'上份输出超长。用单行紧凑 JSON，文本字段使用简短词组，保留全部必填测量。','previous_result':None}
                    else:
                        correction=self.store.get(self.job,'model_validation_feedback',key,{})
                        if (task not in DISTILL_OUTPUT_TASKS or not stage_settings or not stage_settings.max_retries
                                or correction.get('source_call')!=existing['id'] or correction.get('input_hash')!=input_hash
                                or correction.get('status')!='pending'):
                            raise NeedsInput('model_output_invalid','供应商调用已结算，但返回内容未通过结构化校验')
                        validation_feedback={'error':correction['feedback']['error'],'previous_result':None}
                        if attempt>=3:
                            raise NeedsInput('stage_retry_exhausted','需人工补充：'+validation_feedback['error'])
                        if task!='visual_measure' and profile.model_id=='glm-5.3' and 'response_format' not in profile.provider_options:
                            profile=profile.model_copy(update={'provider_options':profile.provider_options | {'response_format':{'type':'json_object'}}})
                        if task=='visual_rules':
                            model_payload=model_payload | {'output_format':'categories 必须是以所给品类名称为键的 JSON 对象。'}
                else:raise NeedsInput('model_budget_unknown','已提交的 Worker 调用缺少可回放结果，须先对账')
        if task in {'organize_collection','refine_style'}:
            recovered=self._paid_collection_response(key,validation_payload,input_hash,profile.model_id,task)
            if recovered is not None:return recovered
        image_reservation=self.config.model_budget.per_image_input_tokens if self.config.model_budget and (self.config.execution=='custom' or self.config.image_set_version) else None
        if task in {'observe_collection','observe_palette'}:
            recovered=self._paid_collection_response(key,payload,input_hash,profile.model_id,task)
            if recovered is not None:return recovered
            if image_reservation is not None:
                # The existing allowance is for a 1024x1024 preview. Bound this
                # smaller contact sheet by its actual pixels; keep ledger caps,
                # the 25% input safety margin and all unknown reservations.
                evidence=payload.get('source_previews') or [payload['contact_sheet']]
                evidence=evidence+payload.get('source_crops',[])
                if payload.get('product_reference'):evidence=evidence+[payload['product_reference']]
                pixels=0
                for asset in evidence:
                    with Image.open(asset['path']) as source:pixels=max(pixels,source.width*source.height)
                image_reservation=min(image_reservation,max(2048,(image_reservation*pixels+1024**2-1)//1024**2))
                identity['collection_image_reservation']={'version':1,'pixels':pixels,'tokens':image_reservation}
                input_hash=digest(identity)
                recovered=self._paid_collection_response(key,payload,input_hash,profile.model_id,task)
                if recovered is not None:return recovered
        pending=self.store.get(self.job,'model_validation_feedback',key)
        if task=='evaluate' and self.config.image_set_version and payload.get('quality_contract'):
            from .quality import planned_crop_scope,planned_layout_scope
            layout_scope=planned_layout_scope(payload['plan'],payload['quality_contract'])
            if layout_scope or planned_crop_scope(payload['plan'],payload['quality_contract'],payload.get('brief','')):
                recovered=self._paid_collection_response(key,validation_payload,input_hash,profile.model_id,task)
                pending=self.store.get(self.job,'model_validation_feedback',key)
                if recovered is not None:
                    if pending and pending['status']=='pending':
                        from .model_audit import record
                        record(self.store,self.job,'model_validation_feedback_history',digest(pending),pending)
                        self.store.put(self.job,'model_validation_feedback',key,pending|{'status':'resolved','resolution':'frozen_planned_layout_evidence_v1' if layout_scope else 'frozen_crop_applicability_v1'})
                    return recovered
        if task=='evaluate' and self.store.get(self.job,'stage_missing_check_policies','eval'):
            frozen=self.store.db.execute('SELECT input_hash FROM stages WHERE job=? AND key=?',(self.job,key)).fetchone()
            if frozen and frozen['input_hash']==input_hash:
                from .learning_optimization import grant_known_missing_checks
                if grant_known_missing_checks(self.store,self.job,task,key):
                    pending=self.store.get(self.job,'model_validation_feedback',key);validation_feedback=pending['feedback']
        if validation_feedback is None and pending and pending['input_hash']==input_hash and pending['status']=='pending':
            validation_feedback=pending['feedback']
        if validation_feedback and task in DISTILL_OUTPUT_TASKS:
            validation_feedback={'error':validation_feedback['error'],'previous_result':None}
        cached=self.store.cached_stage(self.job,key,input_hash)
        if cached is not None:
            result=self.validate_result(task,cached,validation_payload)
            if task=="generate":
                self.tools.confirm_generated(key,payload,result)
            return result
        grant=self.store.get(self.job,'pilot_token_grant','current') if frozen_learning else None
        budget=self.config.model_budget
        if grant:
            # Keep the stage/input identity for paid response replay. Apply the explicit
            # grant to subsequent wire requests and reservations, as for a truncation retry.
            provider_max=grant['output_limits'][profile.model_id]
            budget=budget.model_copy(update={'per_request_output_tokens':provider_max})
        automatic_retry = bool(frozen_learning and uses_frozen_handoff(self.config) and self.config.model_budget)
        retry = self.store.get(self.job,'model_output_headroom',key) if automatic_retry else None
        if automatic_retry:
            previous_call=self.store.db.execute('SELECT id,status FROM model_calls WHERE job=? AND stage=? ORDER BY rowid DESC LIMIT 1',(self.job,key)).fetchone()
            if previous_call and previous_call['status']=='overrun':
                from .model_recovery import output_retry
                retry=output_retry(self.store,self.job,key,input_hash,self.config,previous_call['id'])
            if retry and (retry['input_hash']!=input_hash or retry['model']!=profile.model_id):
                raise AgentError('Automatic output retry input or model changed')
            if retry and previous_call and previous_call['id']!=retry['source_call_id']:
                if previous_call['status'] in {'unknown','reserved','written_off'}:
                    raise NeedsInput('model_budget_unknown','The automatic retry outcome requires reconciliation')
                recovered=self._paid_collection_response(key,validation_payload,input_hash,profile.model_id,task)
                if recovered is not None:return recovered
                raise NeedsInput('model_call_overrun','自动重试已使用，请检查保存的回执和响应。')
            if retry:
                profile=profile.model_copy(update={'provider_options':profile.provider_options|{'max_tokens':retry['tokens']}})
        if self.config.learning_optimization:
            # A crash after receipt persistence must not pay for the same answer
            # again. A truncation can use the existing retry at the approved
            # per-call ceiling, or fall back to smaller compiler blocks.
            latest=self.store.db.execute('SELECT id,status,receipt FROM model_calls WHERE job=? AND stage=? ORDER BY rowid DESC LIMIT 1',(self.job,key)).fetchone()
            saved_response=self.store.get(self.job,'provider_responses',latest['id']) if latest else None
            if (not retry and not compact_visual_retry and latest and latest['status']=='settled' and latest['receipt'] and saved_response
                    and (saved_response['stop_reason']=='length' or frozen_learning and output_truncated(saved_response))):
                if saved_response['stage']!=key or saved_response['model']!=profile.model_id:
                    raise AgentError('Truncated response is outside the frozen model stage')
                details=self.store.get(self.job,'model_call_details',latest['id'],{})
                maximum=budget.per_request_output_tokens
                current=profile.provider_options.get('max_tokens',4096)
                if (not frozen_learning or not grant and (original_profile is not self.config.text_model or profile.model_id!='glm-5.3')
                        or not maximum or maximum<=current or details.get('max_tokens')!=current
                        or not 1<=details.get('attempt',0)<=stage_settings.max_retries):
                    raise NeedsInput('model_output_truncated','stage_output_truncated')
                profile=profile.model_copy(update={'provider_options':profile.provider_options|{'max_tokens':maximum,'stream':True}})
                self.store.event(self.job,key,'model_output_retry',{'prior_call_id':latest['id'],'input_hash':input_hash,
                    'before':current,'after':maximum,'stream':True})
            if validation_feedback is None or task=='synthesize' and model_payload.get('optimization_chunk'):
                recovered=self._paid_collection_response(key,validation_payload,input_hash,profile.model_id,task)
                if recovered is not None:
                    if pending and pending['input_hash']==input_hash and pending['status']=='pending':
                        self.store.put(self.job,'model_validation_feedback',key,pending|{'status':'resolved'})
                    return recovered
                pending=self.store.get(self.job,'model_validation_feedback',key)
                if task=='evaluate_style' and pending and pending['input_hash']==input_hash and pending['status']=='pending':validation_feedback=pending['feedback']
        # A fully received, paid response can survive an accounting pause.
        # cached_stage above has already verified the original input hash.
        calls=self.store.db.execute('SELECT * FROM model_calls WHERE job=? AND stage=? ORDER BY rowid DESC',(self.job,key)).fetchall()
        if calls and self.store.get(self.job,'model_overrun_reviews',calls[0]['id']):
            call=calls[0];review=self.store.get(self.job,'model_overrun_reviews',call['id'])
            saved=self.store.get(self.job,'provider_responses',call['id'])
            stage=self.store.db.execute('SELECT input_hash FROM stages WHERE job=? AND key=?',(self.job,key)).fetchone()
            if not stage or stage['input_hash']!=input_hash or call['status']!='settled' or digest(json.loads(call['receipt']))!=review['receipt_hash'] or digest(json.loads(call['reservation']))!=review['reservation_hash'] or not saved or saved['stage']!=key or saved['model']!=profile.model_id or saved['stop_reason']!='stop' or validation_feedback is not None:
                raise AgentError('Paid response is not safely recoverable')
            result=self.validate_result(task,json.loads(saved['text']),validation_payload)
            if result['is_mock']!=(self.config.execution=='mock'):raise AgentError('Model result provenance mismatch')
            self.store.stage_done(self.job,key,result)
            self.store.put(self.job,'model_response_recoveries',call['id'],{'stage':key,'input_hash':input_hash,'response_hash':digest(saved),'receipt_hash':review['receipt_hash']})
            self.store.event(self.job,key,'stage_succeeded',{'task':task,'recovered_paid_response':call['id'],'is_mock':result['is_mock'],'image_resources':[]})
            return result
        if grant:
            profile=profile.model_copy(update={'provider_options':profile.provider_options|{'max_tokens':provider_max}})
        images,resources=self.image_inputs(task,payload)
        observation_key=None
        if self.config.learning_optimization:
            from .learning_optimization import observation_cache_key
            observation_key=observation_cache_key(self.config,task,payload,profile)
            saved=self.store.get(self.job,'content_observations',observation_key) if observation_key else None
            if saved:
                if digest(saved['result'])!=saved['result_sha256']:raise AgentError('Content observation cache changed')
                result=json.loads(canonical(saved['result']))
                result['frames'][0]['asset_id']=payload['frames'][0]['asset_id']
                result=self.validate_result(task,result,validation_payload)
                self.store.stage_started(self.job,key,input_hash,task);self.store.stage_done(self.job,key,result)
                self.store.event(self.job,key,'content_observation_cache_hit',{'cache_key':observation_key})
                return result
        if task=='refine_style' and model_payload.get('compilation_contract',{}).get('purpose')=='round_style_delta':
            evidence_grant=self.store.get(self.job,'pilot_rule_evidence_retry','current')
            if evidence_grant:
                ids=[o['product_id'] for o in model_payload['observations']]
                if key==evidence_grant['key'] and (ids!=evidence_grant['product_ids'] or input_hash!=evidence_grant['input_hash']):
                    raise AgentError('Authorized rule evidence scope changed')
                for name in ('Rule','RemovedRule'):
                    wire_schema['$defs'][name]['properties']['evidence']['items']={'type':'string','enum':ids}
                wire_schema['description']='规则 evidence 只接受本轮商品 ID：'+json.dumps(ids,ensure_ascii=False)+'。图片编号、说明和坐标写入规则描述。'
        if task=='category_infer':
            from .platforms.category_infer import prompt, validate_payload
            validate_payload(model_payload)
            if images or resources or not self.config.text_model or self.config.limits.stage_requests != 1:
                raise AgentError('类目判断需要单次纯文本模型请求')
            wire_schema['description'] = prompt(self.store.job(self.job)['request']['categories'])
        role="vision" if self.config.text_model and original_profile is self.config.vision_model else "text" if self.config.text_model else None
        if role=="text" and images:raise AgentError("Text Agent cannot receive image inputs")
        if images and profile.model_location=="remote" and not self.config.allow_remote_assets:raise NeedsInput("asset_policy","Remote visual inputs require explicit authorization")
        if self.config.execution=='custom' and profile.provider_module and Path(profile.provider_module).resolve()==(self.project/'services/pi-runner/providers/relay-chat.mjs').resolve():
            if os.environ.get('VSA_RELAY_LIVE_ENABLED')!='1':
                raise NeedsInput('provider_disabled','relay_live_disabled: Relay calls were disabled before submission')
            if not self.config.model_budget:
                raise NeedsInput('model_budget_unknown','Live Relay calls require explicit token limits, currency, prices and monetary ceilings')
            if not os.environ.get('VSA_RELAY_API_KEY','').strip():
                raise NeedsInput('authorization','relay_key_missing: Relay credentials are unavailable before submission')
        if replacement and not self.store.get(self.job,'model_switch_confirmations',digest(policy)):
            from .model_recovery import model_switch_proposal
            model_switch_proposal(self.store,self.job,self.config.model_dump(),policy)
            raise NeedsInput('model_switch','请确认蒸馏模型变更和预计用量费用。')
        self.start()
        self.store.stage_started(self.job,key,input_hash,task)
        output_cap=profile.provider_options.get('max_tokens',4096)
        if budget and budget.per_request_output_tokens is not None:
            if budget.per_request_output_tokens<output_cap:raise NeedsInput('model_budget_exceeded','Requested output exceeds its reservation ceiling')
            if not self.config.learning_optimization:output_cap=self.config.model_budget.per_request_output_tokens
        if task in {'observe_collection','observe_palette','organize_collection'}:output_cap=min(output_cap,profile.provider_options.get('max_tokens',4096))
        output_reservation=None
        if (not grant and not retry and role=='text' and profile.model_id=='glm-5.3' and uses_frozen_handoff(self.config)
                and self.config.model_budget and self.config.model_budget.per_request_output_tokens):
            # The relay has billed reasoning tokens beyond the requested completion cap.
            # Hold the authorized per-call ceiling without increasing max_tokens on the wire.
            output_reservation=self.config.model_budget.per_request_output_tokens
        self.send({"type":"start","protocol_version":1,"stage_run_id":key,"task":task,"payload":model_payload,
                   "budget_namespace":uuid4().hex if self.config.model_budget else None,
                   "learning_optimization":bool(self.config.learning_optimization),
                   "capture_token_context":bool(self.config.learning_optimization and self.config.learning_optimization.unknown_settlement),
                   "max_output_tokens":output_cap,
                   "images":images,"image_resources":resources,"response_schema":wire_schema,
                   'image_token_reservation':image_reservation,
                   "validation_feedback":validation_feedback,
                   "provider_module":profile.provider_module,"model_id":profile.model_id,
                   "provider_options":profile.provider_options,"allow_remote_assets":self.config.allow_remote_assets,"learning_only":self.config.learning_only,"model_role":role,
                   "max_model_requests":1 if field_review else self.config.limits.stage_requests,
                   "max_tool_calls":self.config.limits.stage_tools,
                   "timeout_seconds":timeout})
        deadline=time.monotonic()+timeout+5
        denied=None;last_response=None
        while True:
            self.store.check_cancel(self.job)
            record=self.read(deadline)
            if record.get("stage_run_id") != key:
                raise AgentError("pi result/event stage identity mismatch")
            kind=record["type"]
            if kind in {"reserve","tool_request"}:
                try:
                    if kind=="reserve":
                        category=record["kind"]
                        if category not in {"model_requests","tool_calls"}:
                            raise AgentError("Invalid budget category")
                        stage_limit=self.config.limits.stage_requests if category=="model_requests" else self.config.limits.stage_tools
                        if category=='model_requests' and self.config.model_budget:
                            call=record.get('call_id')
                            if not isinstance(call,str) or len(call)>100:raise AgentError('Invalid model call identity')
                            measurement=None
                            if self.config.learning_optimization and self.config.learning_optimization.unknown_settlement:
                                from .model_maintenance import measure_input
                                if not isinstance(record.get('actual_context'),dict):raise AgentError('Model request token context is missing')
                                measurement=measure_input(self.config,profile.model_id,record['actual_context'],len(images))
                            previous_call=self.store.db.execute('SELECT id FROM model_calls WHERE job=? AND stage=? ORDER BY rowid DESC LIMIT 1',(self.job,key)).fetchone()
                            attempt=len(self.store.db.execute('SELECT id FROM model_calls WHERE job=? AND stage=?',(self.job,key)).fetchall())+1
                            if field_review and attempt!=1:raise NeedsInput('single_view_review_failed','单图复核次数已用完')
                            if task=='generate':attempt=1  # A tool continuation is not a validator retry.
                            if self.config.learning_optimization:
                                from .learning_optimization import check_stage_budget
                                estimate=record.get('input_estimate')
                                bounded=min(self.config.model_budget.per_request_input_tokens,estimate+max(4096,(estimate+3)//4))
                                try:
                                    check_stage_budget(self.store,self.job,self.config,task,key,bounded,output_reservation or record.get('output_cap'),
                                        attempt=attempt,model=profile.model_id,visual_retry_parent=visual_retry_parent)
                                except NeedsInput as error:
                                    if retry:raise NeedsInput('model_call_overrun',str(error)) from error
                                    raise
                            try:
                                ledger.reserve(self.job,call,key,profile.model_id,record.get('input_estimate'),record.get('output_cap'),budget,self.config.limits,
                                                                    output_reservation=output_reservation,context_mode=bool(self.config.learning_optimization) or bool(execution_policy) or compact or task in {'observe_collection','observe_palette','organize_collection'})
                            except NeedsInput as error:
                                if retry and error.reason=='model_budget_exceeded':
                                    raise NeedsInput('model_call_overrun',str(error)) from error
                                raise
                            from .model_audit import annotate
                            from .learning_optimization import category as budget_category
                            resolutions=[]
                            for im in images:
                                with Image.open(BytesIO(base64.b64decode(im['data']))) as source:resolutions.append(list(source.size))
                            annotate(self.store,self.job,call,stage=budget_category(task,key),budget_stage=budget_category(task,key),sub_stage=key,
                                task=task,attempt=attempt,parent_call_id=previous_call['id'] if previous_call else None,
                                idempotency_key=digest({'job':self.job,'key':key,'input_hash':input_hash,'attempt':attempt}),
                                prompt_version=file_hash(self.project/'services/pi-runner/stage-contract.mjs'),schema_version=digest(wire_schema),
                                asset_ids=[ident for r in resources for ident in (
                                    [r['asset_id']] if r.get('asset_id') else
                                    [r['left_target_asset_id'],r['right_output_asset_id']] if r.get('left_target_asset_id') else
                                    [f['asset_id'] for f in r['frames']] if r.get('frames') else
                                    [r.get('source_sha256') or r.get('preview_sha256') or digest(r)])],image_count=len(images),
                                image_resolution=resolutions,re_look_reason=payload.get('re_look_reason'),
                                max_tokens=profile.provider_options.get('max_tokens',4096),reasoning_effort=profile.provider_options.get('reasoning_effort'))
                            if measurement:annotate(self.store,self.job,call,input_measurement=measurement)
                            self.store.put(self.job,'model_request_inputs',call,{'payload':model_payload,'image_resources':resources,
                                'response_schema':wire_schema,'input_hash':input_hash,
                                **({'validation_style':payload['style']} if identity.get('repair_projection') else {}),
                                **({'actual_context':record['actual_context']} if 'actual_context' in record else {})})
                        else:self.store.consume(self.job,category,getattr(self.config.limits,category),key,stage_limit)
                        self.store.event(self.job,key,"budget_grant",{"kind":category})
                        result={"granted":True}
                    elif task=="generate" and record.get("tool")=="image.generate":
                        if not payload.get("loaded_hash"):
                            raise AgentError("Image tool needs a loaded skill receipt")
                        result=self.tools.generate(key,payload)
                    else:
                        raise AgentError("Unregistered tool or invalid stage permission")
                    self.send({"type":"reply","id":record["id"],"ok":True,"result":result})
                except (AgentError, ValueError) as error:
                    denied=error
                    if isinstance(error,NeedsInput) and (error.reason=="image_pending" or self.config.image_adapter=="visual_style_agent.relay_images:RelayImages"):
                        self.send({"type":"cancel"})
                        raise error
                    self.send({"type":"reply","id":record["id"],"ok":False,"error":str(error)})
            elif kind=="event":
                event=record["event"]
                if event['type']=='message_end' and event.get('message',{}).get('role')=='assistant' and event.get('model_call_id'):
                    last_response={
                        'stage':key,'model':profile.model_id,'stop_reason':event['message'].get('stopReason'),
                        'diagnostics':event['message'].get('relay_diagnostics'),
                        'text':'\n'.join(part['text'] for part in event['message'].get('content',[]) if part.get('type')=='text')}
                    self.store.put(self.job,'provider_responses',event['model_call_id'],last_response)
                    from .model_audit import annotate
                    code=event['message'].get('errorMessage')
                    provider_error={'provider_error_code':code} if isinstance(code,str) and re.fullmatch(r'relay_[a-z0-9_]{1,64}',code) else {}
                    annotate(self.store,self.job,event['model_call_id'],finish_reason=event['message'].get('stopReason'),
                        latency_ms=round((time.monotonic()-(deadline-timeout-5))*1000),**provider_error)
                receipt=event.get("message",{}).get("relay_usage") if event["type"]=="message_end" else None
                if self.config.model_budget and event['type']=='message_end' and event.get('message',{}).get('role')=='assistant' and event.get('model_call_id'):
                    try:
                        ledger.settle(self.job,event['model_call_id'],receipt or {})
                    except NeedsInput as error:
                        if not automatic_retry or error.reason!='model_budget_exceeded':raise
                        from .model_recovery import output_retry
                        output_retry(self.store,self.job,key,input_hash,self.config,event['model_call_id'])
                        self.close()
                        return self._run(key,task,payload,validation_feedback,execution_policy=execution_policy)
                    if self.config.learning_optimization:
                        from .learning_forecast import check_burn
                        from .learning_optimization import category as budget_category
                        check_burn(self.store,self.job,self.config,budget_category(task,key))
                    if self.config.learning_optimization and receipt and receipt.get('completion_tokens',0)>profile.provider_options.get('max_tokens',4096)*0.9:
                        self.store.event(self.job,key,'model_output_near_limit',{'call_id':event['model_call_id'],'completion_tokens':receipt['completion_tokens']})
                if receipt is not None:
                    from .relay import validated_usage
                    receipt=validated_usage(receipt)
                    usage_key=f"{key}:{self.store.counters(self.job)['model_requests']}"
                    self.store.put(self.job,"provider_usage",usage_key,receipt | {"stage_run_id":key})
                    self.store.event(self.job,key,"provider_usage",receipt)
                self.store.event(self.job,key,"pi_event",{"event":event["type"],"tool":event.get("toolName"),
                    "stop_reason":event.get("message",{}).get("stopReason")})
            elif kind=="result":
                if denied:
                    raise denied
                if record["status"]!="succeeded":
                    error=record.get("error","pi stage failed")
                    if self.config.learning_optimization:
                        calls_sql='SELECT id FROM model_calls WHERE job=? AND stage=?'
                        if task=='visual_measure':calls_sql+=' ORDER BY rowid DESC LIMIT 1'
                        for row in self.store.db.execute(calls_sql,(self.job,key)):
                            from .model_audit import annotate
                            annotate(self.store,self.job,row['id'],error_class='L3',validation_result=error)
                        if frozen_learning and not retry and output_truncated(last_response):
                            return self._run(key,task,payload,validation_feedback,execution_policy=execution_policy)
                        if task.startswith('visual_') and output_truncated(last_response):
                            if compact_visual_retry and not visual_retry_parent:raise NeedsInput('model_output_truncated','紧凑重试仍达到输出上限')
                            return self._run(key,task,payload,validation_feedback,execution_policy=execution_policy)
                    if task in ('visual_inference','visual_cards') and error=='stage_invalid_json':
                        raise ValueError('响应 JSON 无法解析，请返回所列字段')
                    if task in DISTILL_OUTPUT_TASKS and error=='stage_invalid_json' and stage_settings and stage_settings.max_retries:
                        if validation_feedback and validation_feedback.get('previous_result') is not None:
                            raise NeedsInput('model_output_invalid','模型纠正后仍未返回合法 JSON')
                        return self._run(key,task,payload,execution_policy=execution_policy)
                    if retry:raise NeedsInput('model_call_overrun','自动重试未成功：'+error)
                    if error in {'stage_empty_response','stage_invalid_json'} and task in {'synthesize','author','refine_style'} and model_payload.get('compilation_contract') and validation_feedback is None:
                        feedback={'error':error+'; return a concise complete JSON object, not reasoning or commentary','previous_result':None}
                        self.store.put(self.job,'model_validation_feedback',key,{'input_hash':input_hash,'status':'pending','feedback':feedback})
                        self.store.event(self.job,key,'model_validation_retry',{'error':error})
                        return self._run(key,task,payload,feedback,execution_policy=execution_policy)
                    raise NeedsInput("budget_exceeded" if "budget_exceeded" in error else "model_error",error)
                try:
                    if self.config.learning_optimization:
                        from .learning_optimization import local_repair,narrow_payload
                        repaired,repairs,failed=local_repair(task,record['result'],payload)
                        if repairs:self.store.put(self.job,'model_local_repairs',key,{'repaired':True,'repairs':repairs,'error_class':'L1'})
                        if failed and validation_feedback is None and payload.get('source_previews') and stage_settings.max_retries:
                            partial=narrow_payload(payload,failed)
                            partial['optimization_chunk']='repair'
                            repair_identity={'ids':failed,'layout':partial['carousel_layout_assets']} if 'carousel_layout_assets' in partial else failed
                            replacement=self.run(key+'-repair-'+digest(repair_identity)[:12],task,partial)
                            repaired['frames']+=replacement['frames']
                        record['result']=repaired
                    result=self.validate_result(task,record['result'],validation_payload)
                except (AgentError,ValueError) as error:
                    if isinstance(error,NeedsInput) and error.reason!='learning_incomplete':raise
                    if retry:raise NeedsInput('model_call_overrun','自动重试未通过输出校验：'+str(error)[:500]) from error
                    calls_sql='SELECT id FROM model_calls WHERE job=? AND stage=?'
                    if task=='visual_measure':calls_sql+=' ORDER BY rowid DESC LIMIT 1'
                    failed_call=None
                    for call_row in self.store.db.execute(calls_sql,(self.job,key)):
                        from .model_audit import annotate
                        failed_call=call_row['id']
                        annotate(self.store,self.job,failed_call,validation_result='failed',error_class='L2',validation_error=str(error)[:1000])
                    # One bounded correction with explicit validator feedback. The
                    # original result and bill remain; all new calls need grants.
                    if task in DISTILL_OUTPUT_TASKS and stage_settings and stage_settings.max_retries:
                        if task=='visual_measure' and not field_review and failed_call and self.store.get(self.job,'visual_enum_review_policy','current'):
                            from .visual_measure_review import enum_review_grant
                            if enum_review_grant(self.store,self.job,key,failed_call):
                                return self._run(key,task,payload,execution_policy=execution_policy)
                        if validation_feedback and validation_feedback.get('previous_result') is not None:
                            raise NeedsInput('model_output_invalid','模型依据原始输入纠正后仍未通过校验：'+str(error)[:500]) from error
                        return self._run(key,task,payload,execution_policy=execution_policy)
                    quality=task=='evaluate_style' or task=='evaluate' and bool(payload.get('quality_contract'))
                    if task not in {'observe','observe_collection','observe_palette','organize_collection','initialize','compare','revise','synthesize','refine_style','patch_style','plan','plan_set','evaluate_set'} and not (task=='author' and model_payload.get('compilation_contract')) and not quality or (task=='observe' and not self.config.learning_images):raise
                    feedback={'error':str(error)[:1000],'previous_result':record['result']}
                    self.store.put(self.job,'model_validation_feedback',key,{'input_hash':input_hash,'status':'pending','feedback':feedback})
                    if validation_feedback is not None:
                        if isinstance(error,NeedsInput) and error.reason=='learning_incomplete':raise
                        if quality:raise NeedsInput('quality_evidence','Quality evidence is invalid after one bounded correction; inspect the saved image and receipts') from error
                        raise
                    self.store.event(self.job,key,'model_validation_retry',{'error':str(error)[:1000]})
                    return self._run(key,task,payload,feedback,execution_policy=execution_policy)
                if result["is_mock"] != (self.config.execution=="mock"):
                    raise AgentError("Model result provenance mismatch")
                if task=="generate":
                    self.tools.confirm_generated(key,payload,result)
                self.store.stage_done(self.job,key,result)
                if observation_key:
                    self.store.put(self.job,'content_observations',observation_key,{'result':result,'result_sha256':digest(result)})
                for call_row in self.store.db.execute('SELECT id FROM model_calls WHERE job=? AND stage=? ORDER BY rowid DESC LIMIT 1',(self.job,key)):
                    from .model_audit import annotate
                    annotate(self.store,self.job,call_row['id'],validation_result='passed')
                if validation_feedback is not None:
                    self.store.put(self.job,'model_validation_feedback',key,{'input_hash':input_hash,'status':'resolved','feedback':validation_feedback})
                self.store.event(self.job,key,"stage_succeeded",{"task":task,"usage":record["usage"],
                    "is_mock":result["is_mock"],"image_resources":resources})
                return result
            else:
                raise AgentError("Unknown pi protocol record")

    def close(self):
        if self.process:
            try:
                self.send({"type":"cancel"})
                self.process.stdin.close()
                self.process.wait(timeout=3)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                self.process.kill()
                self.process.wait()
            self.process.stdout.close()
            self.selector.close()
            self.stderr.close()
            self.process=None
            self.buffer=b""
