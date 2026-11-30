from __future__ import annotations

import io
import json
import stat
import zipfile
from pathlib import Path, PurePosixPath

from .domain import AgentError, SkillDraft, Style
from .storage import Store, atomic_write, canonical, digest, file_hash, write_json
from .validation import validate_comparison, validate_observation


def validate_style(style: dict, products: list[dict], assets: set[str] | None = None) -> dict:
    """assets: registered visual-input ids ("<product>:<n>"). Only those exact ids
    are credited to their product; an unregistered image number stays foreign."""
    result = Style.model_validate(style).model_dump()
    identities = {p["id"] for p in products}
    known_assets = {a for a in (assets or ()) if a.rsplit(":", 1)[0] in identities}
    if len(result["support_products"]) != len(set(result["support_products"])):
        raise AgentError("Repeated product support")
    if not set(result["support_products"]) <= identities:
        raise AgentError("Style cites unknown products")
    rule_ids = [r["id"] for r in result["rules"]]
    if len(rule_ids) != len(set(rule_ids)):
        raise AgentError("Duplicate rule ids")
    for rule in result["rules"]:
        # A registered visual-input id credits its studied product; anything else stays foreign.
        rule["evidence"]=list(dict.fromkeys(e.rsplit(":",1)[0] if e in known_assets else e for e in rule["evidence"]))
        if not set(rule["evidence"]) <= identities:
            foreign=sorted(set(rule["evidence"])-identities)
            raise AgentError("Style rule cites evidence outside the collected bundle: "+", ".join(foreign)[:300]
                             +"; allowed product ids: "+", ".join(sorted(identities)))
        if not rule["instruction"].strip() or len(rule["evidence"])!=len(set(rule["evidence"])):
            raise AgentError("Rule instructions must be nonblank and evidence unique")
    if set(result["support_products"])!=identities:
        raise AgentError("Style learning scope must include all studied products")
    if result["validation_status"]!=("mock_only" if result["is_mock"] else "unvalidated"):
        raise AgentError("Style validation status does not match provenance")
    for field,values,declared in (
        ("dimension",{"product","lighting","layout","detail","outfit"},result["missing_dimensions"]),
        ("layer",{"brand_visual","category","task_recipe"},result["missing_layers"]),
    ):
        present={r[field] for r in result["rules"]}
        if len(declared)!=len(set(declared)) or set(declared)!=(values-present):
            raise AgentError(f"Style {field} coverage must explicitly declare missing values")
    return result


def validate_learning(products: list[dict], evidence: dict, expected_count: int):
    seed=evidence["seed"]
    rounds=evidence["rounds"]
    if len(rounds)!=expected_count or len(products)!=expected_count+1:
        raise AgentError("Learning evidence does not match the declared reference count")
    by_id={p["id"]:p for p in products}
    if len(by_id)!=len(products) or seed["product_id"] not in by_id:
        raise AgentError("Learning evidence has duplicate or unknown products")
    if len({p["sha256"] for p in products})!=len(products):
        raise AgentError("Learning evidence repeats the same image across products")
    studied=[by_id[seed["product_id"]]]
    visual=evidence.get('visual_inputs',{})
    if visual and set(visual)!=set(by_id):raise AgentError('Visual evidence must cover every learned product')
    hashes=[row['source_sha256'] for receipt in visual.values() for row in receipt['images']]
    if len(hashes)!=len(set(hashes)):raise AgentError('Visual evidence repeats an image across products')
    validate_observation(seed["observation"],studied[0],visual.get(studied[0]['id']))
    previous=validate_style(seed["style"],studied)
    from .storage import digest
    for index,record in enumerate(rounds,1):
        product=by_id.get(record["product_id"])
        if record["index"]!=index or not product or product["id"] in {p["id"] for p in studied}:
            raise AgentError("Learning rounds are not distinct and sequential")
        if record["input_style_hash"]!=digest(previous):
            raise AgentError("Learning style chain was changed")
        validate_observation(record["observation"],product,visual.get(product['id']))
        comparison=validate_comparison(record["comparison"],product,previous)
        studied.append(product)
        current=validate_style(record["output_style"],studied)
        for rule in current["rules"]:
            if rule["id"] in comparison["supported"] and product["id"] not in rule["evidence"]:
                raise AgentError("Revised rule omitted its supporting observation")
        previous=current
    revisions=evidence.get('revisions',[])
    if not isinstance(revisions,list):raise AgentError('Invalid learning revision evidence')
    last=1
    base_rounds=min((r['lineage']['base_round_count'] for r in revisions if r.get('lineage')),default=len(rounds))
    legacy_scope={seed['product_id']}|{r['product_id'] for r in rounds[:base_rounds]}
    previous_lineage=None
    for row in revisions:
        if not isinstance(row,dict) or set(row) not in ({'revision','feedback','refreshed','observations'},{'revision','feedback','refreshed','observations','lineage'}) or type(row['revision']) is not int or row['revision']<=last or type(row['refreshed']) is not bool or not isinstance(row['feedback'],str) or not row['feedback'].strip():
            raise AgentError('Invalid learning revision evidence')
        last=row['revision']
        observations=row['observations']
        if row.get('lineage'):
            from .learning_refinement import validate_lineage
            scope=validate_lineage(row,products,rounds,seed['product_id'])
            if previous_lineage and row['lineage']['parent_style']!=previous_lineage['output_style']:raise AgentError('Refinement style inheritance was changed')
            previous_lineage=row['lineage']
        else:scope=legacy_scope
        if not isinstance(observations,list) or len(observations)!=len(scope) or {o.get('product_id') for o in observations if isinstance(o,dict)}!=scope:
            raise AgentError('Revision observations must cover every learned product exactly once')
        for observation in observations:
            product=by_id[observation['product_id']]
            validate_observation(observation,product,visual.get(product['id']))
            if observation['is_mock']!=product['is_mock']:raise AgentError('Revision observation provenance mismatch')
    return {"reference_count":expected_count,"product_count":len(products),
            "dimensions":sorted({r["dimension"] for r in previous["rules"]}),
            "missing_dimensions":previous["missing_dimensions"],"missing_layers":previous["missing_layers"]}


def package_skill(store: Store, job: str, style: dict, draft: dict, revision: int, evidence: dict | None=None) -> dict:
    import hashlib
    expected_count=len(evidence["rounds"]) if evidence else store.job(job)["config"]["reference_count"]
    evidence=evidence or {"seed":store.get(job,"seed_learning","seed"),"rounds":store.rounds(job)}
    revisions={row['revision']:row for row in evidence.get('revisions',[])}
    for row in store.records(job,'learning_revisions'):
        if row['revision']<=revision:
            if row['revision'] in revisions and revisions[row['revision']]!=row:raise AgentError('Learning revision evidence changed')
            revisions[row['revision']]=row
    if revisions:evidence=evidence | {'revisions':[revisions[key] for key in sorted(revisions)]}
    visual={r['product_id']:r for r in store.records(job,'visual_inputs')}
    if visual:evidence=evidence | {'visual_inputs':visual}
    if not evidence["seed"]:
        raise AgentError("Missing seed learning evidence")
    used={evidence["seed"]["product_id"]} | {r["product_id"] for r in evidence["rounds"]}
    products=[p for p in store.records(job,"products") if p["id"] in used]
    style=validate_style(style,products)
    if evidence.get('revisions') and evidence['revisions'][-1].get('lineage') and evidence['revisions'][-1]['lineage']['output_style']!=style:
        raise AgentError('Compiled style differs from the latest refinement')
    coverage=validate_learning(products,evidence,expected_count)
    coverage["compiled_style"]={"dimensions":sorted({r["dimension"] for r in style["rules"]}),
                               "missing_dimensions":style["missing_dimensions"],"missing_layers":style["missing_layers"],
                               "rule_support":{r["id"]:len(r["evidence"]) for r in style["rules"]}}
    if any(style["is_mock"]!=p["is_mock"] for p in products):
        raise AgentError("Skill provenance does not match learning assets")
    draft=SkillDraft.model_validate(draft).model_dump()
    rule_ids={r["id"] for r in style["rules"]}
    if not draft["instructions"].strip() or not draft["recipes"] or any(not r.get("rule_ids") or not set(r["rule_ids"]) <= rule_ids for r in draft["recipes"]):
        raise AgentError("Recipe references unknown rules")
    job_config=store.job(job)['config']
    optimization=job_config.get('learning_optimization')
    quality=None;scope_receipt=None;raw_compiled_style=None;raw_quality=None
    if optimization:
        from .learning_quality import quality_report,render_skill,narrow_single_product_scopes
        from .frozen_platform import FROZEN_ADAPTER
        # Single-product observations cannot become broad claims in a first compiled candidate.
        frozen_learning=job_config.get('learning_only') and job_config['platform_adapter']==FROZEN_ADAPTER
        if (job_config.get('image_set_version') or frozen_learning) and revision==1 and not evidence.get('revisions'):
            raw_compiled_style=style;normalized,changes=narrow_single_product_scopes(style,used)
            saved=store.get(job,'compilation_scope_normalizations',str(revision))
            if changes:
                scope_receipt={'version':1,'input_sha256':digest(style),'output_sha256':digest(normalized),'changes':changes}
                if saved and saved!=scope_receipt:raise AgentError('Scope normalization input changed without a new revision')
                store.put(job,'compilation_scope_sources',str(revision),style)
                store.put(job,'compilation_scope_normalizations',str(revision),scope_receipt)
                style=validate_style(normalized,products)
            elif saved and saved['output_sha256']==digest(style):
                scope_receipt=saved;raw_compiled_style=store.get(job,'compilation_scope_sources',str(revision))
                if not raw_compiled_style or digest(raw_compiled_style)!=saved['input_sha256']:raise AgentError('Scope normalization source changed')
            elif saved:raise AgentError('Scope normalization input changed without a new revision')
            if scope_receipt:
                raw_quality=quality_report(raw_compiled_style,used,dimensions=optimization['dimensions'],minimum=optimization['min_rules_per_dimension'],max_share=optimization['max_dimension_share'])
                store.put(job,'learning_quality_history',digest(raw_quality),{'revision':revision,'style_sha256':digest(raw_compiled_style),'report':raw_quality})
        quality=quality_report(style,used,dimensions=optimization['dimensions'],minimum=optimization['min_rules_per_dimension'],max_share=optimization['max_dimension_share'])
        store.put(job,'learning_quality',str(revision),quality)
        if not quality['passed']:
            from .domain import NeedsInput
            raise NeedsInput('learning_quality','Skill coverage gate failed; inspect learning_quality before dimension repair')
        instructions=render_skill(style,draft,products)
    else:instructions = "---\nname: visual-style\ndescription: Fixed visual rules and recipes for a target product\n---\n\n" + draft["instructions"]
    files={"SKILL.md":instructions.encode(),"references/style.json":canonical(style).encode(),
           "references/recipes.json":canonical(draft["recipes"]).encode(),
           "evidence/rounds.json":canonical(evidence["rounds"]).encode(),
           "evidence/seed.json":canonical(evidence["seed"]).encode(),
           "evidence/coverage.json":canonical(coverage).encode()}
    if quality:files['evidence/quality.json']=canonical(quality).encode()
    if scope_receipt:
        files['evidence/scope-normalization.json']=canonical(scope_receipt).encode()
        files['evidence/raw-compiled-style.json']=canonical(raw_compiled_style).encode()
        files['evidence/quality-before-scope-normalization.json']=canonical(raw_quality).encode()
    if evidence.get('revisions') and evidence['revisions'][-1].get('lineage',{}).get('patch_receipt'):
        files['evidence/feedback-diff.json']=canonical(evidence['revisions'][-1]['lineage']['patch_receipt']).encode()
    index=[]
    for p in products:
        data=Path(p["asset"]).read_bytes()
        if hashlib.sha256(data).hexdigest()!=p["sha256"]:
            raise AgentError("Source reference asset changed")
        relative=f"assets/{p['id']}.png"
        # Identifiers cannot be used as filesystem paths.
        if len(PurePosixPath(relative).parts)!=2 or PurePosixPath(relative).name!=f"{p['id']}.png":
            raise AgentError("Invalid product id for package path")
        files[relative]=data
        index.append({k:v for k,v in p.items() if k!="asset"} | {"resource":relative})
    files["assets/reference-index.json"]=canonical(index).encode()
    from .collection_bundle import bundle_collections
    collections,collection_files=bundle_collections(store,job,products)
    files.update(collection_files)
    if evidence.get('revisions'):files['evidence/revisions.json']=canonical(evidence['revisions']).encode()
    if evidence.get('visual_inputs'):
        from .learning_inputs import validate_inputs,resource_fields
        bundled={}
        for ident,receipt in evidence['visual_inputs'].items():
            root=store.root/'jobs'/job/'learning-inputs'/ident
            # Reused packages already materialize the same verified evidence tree.
            def read(name):
                path=(root/name).resolve()
                if not path.is_relative_to(root.resolve()):raise AgentError('Visual evidence path escaped')
                return path.read_bytes()
            validate_inputs(receipt,read)
            rows=[]
            for row in receipt['images']:
                item=dict(row)
                for key in resource_fields(row):
                    relative=f"assets/visual/{ident}/{Path(row[key]).name}"
                    files[relative]=read(row[key]);item[key]=relative
                rows.append(item)
            bundled[ident]=receipt | {'images':rows}
        files['evidence/visual-inputs.json']=canonical(bundled).encode()
    from .presentation import compile_presentation
    presentation=compile_presentation(evidence)
    if presentation:files['references/presentation.json']=canonical(presentation).encode()
    from .template_previews import build_previews
    overlays,overlay_index=build_previews(presentation,evidence.get('visual_inputs',{}),
        lambda ident,name:(store.root/'jobs'/job/'learning-inputs'/ident/name).read_bytes())
    if overlays:
        files.update(overlays)
        files['references/presentation-previews.json']=canonical(overlay_index).encode()
    files["references/qa.json"]=canonical({"preserve":["structure","color","pattern","logo"],
                                           "human_confirmation_required":True}).encode()
    models=sorted({row[0] for row in store.db.execute("SELECT model FROM model_calls WHERE job=? AND receipt IS NOT NULL",(job,))})
    if models:files['evidence/models.json']=canonical(models).encode()
    manifest={"schema_version":4 if collections else 3 if evidence.get('visual_inputs') else 2,"revision":revision,"is_mock":style["is_mock"],
              "reference_count":len(evidence["rounds"]),
              "validation_status":style["validation_status"],"entry":"SKILL.md",
              "tools":["image.generate"],"files":{k:hashlib.sha256(v).hexdigest() for k,v in sorted(files.items())}}
    files["manifest.json"]=canonical(manifest).encode()
    archive=io.BytesIO()
    with zipfile.ZipFile(archive,"w",zipfile.ZIP_DEFLATED) as z:
        for name,data in sorted(files.items()):
            item=zipfile.ZipInfo(name,(2026,1,1,0,0,0))
            item.compress_type=zipfile.ZIP_DEFLATED
            item.external_attr=0o100644<<16
            z.writestr(item,data)
    archive_hash=hashlib.sha256(archive.getvalue()).hexdigest()
    directory=store.root/"jobs"/job/"skills"/archive_hash
    prior=store.get(job,"skill_artifacts",archive_hash)
    archive_path=Path(prior["archive"]) if prior else directory/"visual-style.zip"
    if archive_path.exists() and file_hash(archive_path)!=archive_hash:
        raise AgentError("Immutable skill archive was modified")
    if not archive_path.exists():
        atomic_write(archive_path,archive.getvalue())
    from .skill_directory import local_directory
    result=prior or {"archive":str(archive_path),"sha256":archive_hash,"revision":revision,
                     "is_mock":style["is_mock"]}
    location=local_directory(result)
    if not prior:
        result.update(location)
        store.put(job,"skill_artifacts",archive_hash,result)
    for row in overlay_index:
        store.put(job,'presentation_previews',row['sha256'],row|{'path':str(Path(location['directory'])/row['resource'])})
    return result


def load_skill(artifact: dict, materialize_dir: Path | None=None) -> dict:
    import hashlib
    archive=Path(artifact["archive"])
    if file_hash(archive)!=artifact["sha256"]:
        raise AgentError("Skill archive hash mismatch")
    with zipfile.ZipFile(archive) as z:
        names=z.namelist()
        if len(set(names))!=len(names) or sum(i.file_size for i in z.infolist())>100_000_000:
            raise AgentError("Invalid or oversized skill package")
        for item in z.infolist():
            path=PurePosixPath(item.filename)
            if path.is_absolute() or ".." in path.parts or "\\" in item.filename or stat.S_ISLNK(item.external_attr>>16):
                raise AgentError("Unsafe skill archive entry")
        manifest=json.loads(z.read("manifest.json"))
        if manifest.get("schema_version") not in {1,2,3,4} or manifest.get("tools")!=["image.generate"]:
            raise AgentError("Unsupported skill manifest or tool expansion")
        if set(names)!=set(manifest["files"])|{"manifest.json"}:
            raise AgentError("Skill file inventory mismatch")
        for name,expected in manifest["files"].items():
            if hashlib.sha256(z.read(name)).hexdigest()!=expected:
                raise AgentError("Skill file hash mismatch")
        index=json.loads(z.read("assets/reference-index.json"))
        reference_images=[]
        if materialize_dir is not None:
            for item in index:
                resource=item["resource"]
                if resource not in manifest["files"] or not resource.startswith("assets/"):
                    raise AgentError("Reference is outside the validated package inventory")
                path=materialize_dir/resource
                atomic_write(path,z.read(resource))
                reference_images.append({"id":item["id"],"path":str(path.resolve()),"sha256":manifest["files"][resource]})
        style=validate_style(json.loads(z.read("references/style.json")),index)
        if any(p["is_mock"]!=manifest["is_mock"] for p in index) or style["is_mock"]!=manifest["is_mock"]:
            raise AgentError("Loaded skill provenance mismatch")
        evidence=None
        if manifest['schema_version']==3 or manifest['schema_version']==4 and 'evidence/visual-inputs.json' in names:
            from .learning_inputs import validate_inputs,resource_fields
            visual=json.loads(z.read('evidence/visual-inputs.json'))
            if not isinstance(visual,dict) or set(visual)!={p['id'] for p in index}:
                raise AgentError('Visual evidence must cover every learned product')
            for ident,receipt in visual.items():
                def read(name):
                    if name not in manifest['files'] or not name.startswith(f'assets/visual/{ident}/'):raise AgentError('Visual evidence is outside the archive inventory')
                    return z.read(name)
                validate_inputs(receipt,read)
                product=next((p for p in index if p['id']==ident),None)
                if not product or receipt['product_id']!=ident or receipt['source_url']!=product['source_url'] or receipt['primary_sha256']!=product['sha256']:
                    raise AgentError('Visual evidence differs from the collected product')
                if materialize_dir:
                    for row in receipt['images']:
                        for field in resource_fields(row):atomic_write(materialize_dir/row[field],read(row[field]))
        else:visual={}
        if manifest["schema_version"] in {2,3,4}:
            evidence={"seed":json.loads(z.read("evidence/seed.json")),"rounds":json.loads(z.read("evidence/rounds.json"))}
            if 'evidence/revisions.json' in manifest['files']:
                evidence['revisions']=json.loads(z.read('evidence/revisions.json'))
                if not evidence['revisions'] or evidence['revisions'][-1].get('revision',0)>manifest['revision']:raise AgentError('Revision evidence exceeds package version')
            if visual:evidence['visual_inputs']=visual
            if evidence.get('revisions') and evidence['revisions'][-1].get('lineage') and evidence['revisions'][-1]['lineage']['output_style']!=style:
                raise AgentError('Loaded style differs from the latest refinement')
            coverage=validate_learning(index,evidence,manifest["reference_count"])
            coverage["compiled_style"]={"dimensions":sorted({r["dimension"] for r in style["rules"]}),
                                       "missing_dimensions":style["missing_dimensions"],"missing_layers":style["missing_layers"],
                                       "rule_support":{r["id"]:len(r["evidence"]) for r in style["rules"]}}
            if coverage!=json.loads(z.read("evidence/coverage.json")):
                raise AgentError("Loaded learning coverage mismatch")
        collections=None
        if manifest['schema_version']==4:
            from .collection_bundle import validate_collections
            collections=validate_collections(json.loads(z.read('references/collections.json')),index,z.read)
            if materialize_dir:
                for row in collections['products']:
                    for asset in row['assets']:atomic_write(materialize_dir/asset['resource'],z.read(asset['resource']))
        instructions=z.read(manifest["entry"]).decode()
        quality=None
        if 'evidence/quality.json' in names:
            from .learning_quality import quality_report
            quality=json.loads(z.read('evidence/quality.json'))
            # Thresholds are frozen with the report; loading recomputes facts.
            recomputed=quality_report(style,[p['id'] for p in index],dimensions=quality.get('policy',{}).get('dimensions',('layout','lighting','outfit','product','detail')),
                minimum=quality.get('policy',{}).get('minimum',2),max_share=quality.get('policy',{}).get('max_share',0.5))
            if quality!=recomputed or not quality['passed']:raise AgentError('Skill quality report differs from its rules')
        scope_files={'evidence/scope-normalization.json','evidence/raw-compiled-style.json','evidence/quality-before-scope-normalization.json'}
        if scope_files.intersection(names):
            if not scope_files.issubset(names) or quality is None:raise AgentError('Incomplete scope normalization evidence')
            from .learning_quality import narrow_single_product_scopes,quality_report
            audit=json.loads(z.read('evidence/scope-normalization.json'));raw=json.loads(z.read('evidence/raw-compiled-style.json'))
            normalized,changes=narrow_single_product_scopes(raw,[p['id'] for p in index])
            if audit!={'version':1,'input_sha256':digest(raw),'output_sha256':digest(style),'changes':changes} or normalized!=style:
                raise AgentError('Scope normalization changed facts, evidence or another rule field')
            before=quality_report(raw,[p['id'] for p in index],dimensions=quality['policy']['dimensions'],minimum=quality['policy']['minimum'],max_share=quality['policy']['max_share'])
            if before!=json.loads(z.read('evidence/quality-before-scope-normalization.json')):raise AgentError('Raw scope coverage report changed')
        recipes=json.loads(z.read("references/recipes.json"))
        if not recipes or any(not r.get("rule_ids") or not set(r["rule_ids"])<={x["id"] for x in style["rules"]} for r in recipes):
            raise AgentError("Invalid loaded recipe references")
        from .presentation import compile_presentation
        presentation=compile_presentation(evidence) if evidence else None
        if 'references/presentation.json' in names:
            if json.loads(z.read('references/presentation.json'))!=presentation:
                raise AgentError('Compiled presentation differs from frozen observations')
        elif presentation:
            raise AgentError('Package omitted its learned presentation')
        from .template_previews import build_previews
        overlays,overlay_index=build_previews(presentation,visual,lambda _ident,name:z.read(name))
        if overlays:
            if 'references/presentation-previews.json' not in names or json.loads(z.read('references/presentation-previews.json'))!=overlay_index:
                raise AgentError('Presentation overlay index differs from its evidence')
            for name,data in overlays.items():
                if name not in names or z.read(name)!=data:raise AgentError('Presentation overlay cannot be reproduced')
                if materialize_dir:atomic_write(materialize_dir/name,data)
        models=json.loads(z.read('evidence/models.json')) if 'evidence/models.json' in names else []
        if not isinstance(models,list) or any(not isinstance(model,str) or not model.strip() for model in models) or models!=sorted(set(models)):
            raise AgentError('Invalid Skill model provenance')
        return {"sha256":artifact["sha256"],"instructions":instructions,"style":style,
                "recipes":recipes,"reference_index":index,"reference_images":reference_images,"file_count":len(names),
                "is_mock":manifest["is_mock"],"learning_evidence":evidence,"revision":manifest["revision"]} | ({'presentation':presentation} if presentation else {}) | ({'presentation_previews':overlay_index} if overlays else {}) | ({'collections':collections} if collections else {}) | ({'quality':quality} if quality else {}) | ({'models':models} if models else {})


def repeats_learning_image(artifact: dict,target: Path) -> bool:
    """Exact decoded-pixel check includes selected details and previews, not only primary PNG bytes."""
    import hashlib
    from .learning_inputs import resource_fields
    from PIL import Image
    def pixels(data):
        with Image.open(io.BytesIO(data)) as source:
            image=source.convert('RGB')
            return hashlib.sha256(str(image.size).encode()+image.tobytes()).hexdigest()
    loaded=load_skill(artifact);target_hash=pixels(target.read_bytes())
    names={row['resource'] for row in loaded['reference_index']}
    for receipt in (loaded['learning_evidence'] or {}).get('visual_inputs',{}).values():
        for row in receipt['images']:names.update(row[field] for field in resource_fields(row))
    with zipfile.ZipFile(artifact['archive']) as archive:
        return any(pixels(archive.read(name))==target_hash for name in sorted(names))
