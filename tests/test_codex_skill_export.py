import json
from pathlib import Path
import subprocess
import zipfile

import pytest

from visual_style_agent.codex_skill import export_codex_skill
from visual_style_agent.domain import AgentConfig,AgentError,Limits
from visual_style_agent.engine import Agent
from visual_style_agent.skills import load_skill,package_skill
from visual_style_agent.storage import file_hash
from visual_style_agent.service import Service,ServiceError
from test_v4_learning import install_collection

PROJECT=Path(__file__).resolve().parents[1]


def test_automatic_compilation_exports_a_portable_source_bound_skill_and_replays_without_model_calls(tmp_path,monkeypatch):
    install_collection(monkeypatch)
    a=Agent(tmp_path/'data',PROJECT)
    try:
        j=a.create(AgentConfig(learning_only=True,learning_images=True,learning_compilation_version=1,limits=Limits(image_calls=0)))
        result=a.run(j);assert result['reason']=='learning_review'
        exports=a.store.records(j,'codex_skill_exports');assert len(exports)==1
        exported=exports[0];source=result['waiting']['artifact'];loaded=load_skill(source)
        assert result['codex_skill_exports']==exports
        service=Service(a.root)
        try:
            assert exported['sha256'] not in {r['id'] for r in service.artifacts(j)}
            with pytest.raises(ServiceError) as missing:service.artifact(j,exported['sha256'])
            assert missing.value.status==404
            assert service.artifact(j,exported['sha256'],review_preview=True)==Path(exported['archive']).resolve()
        finally:service.close()
        assert exported['source_artifact_sha256']==source['sha256'] and file_hash(Path(exported['archive']))==exported['sha256']
        assert exported['selected_sources']==len(loaded['presentation']['templates']) and exported['recipes']==len(loaded['recipes'])
        clone=tmp_path/'portable'
        with zipfile.ZipFile(exported['archive']) as z:
            assert all(not n.startswith('/') and '..' not in Path(n).parts for n in z.namelist());z.extractall(clone)
        root=clone/'visual-style';command=['python3',str(root/'scripts/select_template.py'),'--recipe',loaded['recipes'][0]['id']]
        p=subprocess.run(command,cwd=tmp_path,capture_output=True,text=True,check=True);selected=json.loads(p.stdout)
        assert selected['recipe']['source_asset_id']==selected['template']['asset_id']
        image=root/selected['template']['reference_image'];assert file_hash(image)==selected['template']['reference_sha256']
        image.write_bytes(b'changed');assert subprocess.run(command,cwd=tmp_path,capture_output=True).returncode!=0
        before=a.store.counters(j);a.run(j);assert a.store.counters(j)==before
        assert export_codex_skill(source,Path(exported['archive']).parent)==exported
        (Path(exported['entry'])).write_text('changed')
        with pytest.raises(AgentError,match='Immutable Codex export'):export_codex_skill(source,Path(exported['archive']).parent)
        Path(exported['archive']).write_bytes(b'changed archive')
        service=Service(a.root)
        try:
            with pytest.raises(ServiceError,match='Artifact changed'):service.artifact(j,exported['sha256'],review_preview=True)
        finally:service.close()
    finally:a.close()


def test_export_rejects_a_recipe_that_invents_its_template(tmp_path,monkeypatch):
    install_collection(monkeypatch)
    a=Agent(tmp_path/'data',PROJECT)
    try:
        j=a.create(AgentConfig(learning_only=True,learning_images=True,limits=Limits(image_calls=0)))
        result=a.run(j);loaded=load_skill(result['waiting']['artifact'])
        draft={'name':'fixture','instructions':'MOCK fixture','recipes':[loaded['recipes'][0]|{'source_asset_id':'invented:99'}],'is_mock':True}
        artifact=package_skill(a.store,j,loaded['style'],draft,2)
        with pytest.raises(AgentError,match='source-bound'):export_codex_skill(artifact,tmp_path/'export')
    finally:a.close()
