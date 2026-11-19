import json
import socket
from pathlib import Path

import pytest

from visual_style_agent.cli import main
from visual_style_agent.integration import IntegrationPreparation, preparation_report


def prepared(tmp_path):
    target=tmp_path/"target.png"
    from PIL import Image
    Image.new("RGB",(128,128)).save(target)
    return {
        "platform":{"name":"Fixture store","site_url":"https://store.example/brand","brand":"Fixture",
            "category":"shoes","access_mode":"public_http",
            "product_urls":[f"https://store.example/products/{i}" for i in range(6)]},
        "vision":{"service":"Fixture vision","api_docs_url":"https://docs.example/vision",
            "base_url":"https://api.example/v1","api_type":"vendor-confirmation-pending","model_id":"vision-fixture","api_key_env":"VSA_VISION_API_KEY"},
        "images":{"service":"Fixture images","api_docs_url":"https://docs.example/images",
            "base_url":"https://api.example/v1","api_type":"vendor-confirmation-pending","model_id":"image-fixture","api_key_env":"VSA_IMAGE_API_KEY"},
        "acceptance":{"target_url":"https://store.example/products/unseen","target_image":str(target),
            "budget_amount":10,"allow_remote_assets":True},
    }


def test_preparation_is_offline_and_never_reports_live_success(tmp_path,monkeypatch):
    monkeypatch.setattr(socket,"getaddrinfo",lambda *a,**k:pytest.fail("Readiness must not access DNS"))
    report=preparation_report(IntegrationPreparation.model_validate(prepared(tmp_path)),
        {"VSA_VISION_API_KEY":"secret-vision-value","VSA_IMAGE_API_KEY":"secret-image-value"})
    assert report["preparation_complete"] and not report["live_test_authorized"] and not report["live_services_verified"]
    assert "secret-" not in json.dumps(report)
    value=prepared(tmp_path);value["acceptance"]["target_url"]=""
    assert preparation_report(IntegrationPreparation.model_validate(value),
        {"VSA_VISION_API_KEY":"fixture","VSA_IMAGE_API_KEY":"fixture"})["preparation_complete"]


def test_blank_template_lists_missing_selections_without_credentials():
    template=Path(__file__).resolve().parents[1]/"config"/"integration-preparation.example.json"
    report=preparation_report(IntegrationPreparation.model_validate_json(template.read_text()),{})
    assert not report["preparation_complete"]
    assert {"platform.name","vision.model_id","images.base_url","acceptance.budget_amount","acceptance.allow_remote_assets"}<=set(report["missing"])


@pytest.mark.parametrize("edit,expected",[
    ("duplicate","platform.product_urls (duplicate URLs)"),
    ("leakage","acceptance.target_url (learning product cannot be the target)"),
    ("credential_url","vision.base_url"),
    ("query_secret","images.base_url"),
    ("wrong_scheme","platform.site_url"),
    ("unsafe_env","vision.api_key_env"),
])
def test_invalid_preparation_is_rejected_without_echoing_values(tmp_path,edit,expected):
    value=prepared(tmp_path)
    if edit=="duplicate":value["platform"]["product_urls"][-1]=value["platform"]["product_urls"][0]+"?utm_source=fixture"
    elif edit=="leakage":value["acceptance"]["target_url"]=value["platform"]["product_urls"][0]+"#photo"
    elif edit=="credential_url":value["vision"]["base_url"]="https://name:private-secret@api.example/v1"
    elif edit=="query_secret":value["images"]["base_url"]="https://api.example/v1?token=private-secret"
    elif edit=="wrong_scheme":value["platform"]["site_url"]="mock://catalog/brand"
    else:value["vision"]["api_key_env"]="private-secret"
    report=preparation_report(IntegrationPreparation.model_validate(value),{})
    assert expected in report["invalid"] and not report["preparation_complete"]
    assert "private-secret" not in json.dumps(report)


def test_platform_auth_and_missing_local_asset_are_reported(tmp_path):
    value=prepared(tmp_path)
    value["platform"].update(access_mode="official_api",credential_env="VSA_PLATFORM_API_TOKEN")
    value["acceptance"]["target_image"]=str(tmp_path/"missing.png")
    report=preparation_report(IntegrationPreparation.model_validate(value),{})
    assert "platform.credential_env.value" in report["missing"] and "acceptance.target_image.file" in report["missing"]
    value["platform"]["access_mode"]="browser_session"
    report=preparation_report(IntegrationPreparation.model_validate(value),{})
    assert "platform.account_id" in report["missing"]


def test_cli_validation_never_echoes_accidental_secret_or_creates_data(tmp_path,capsys):
    path=tmp_path/"preparation.json"
    path.write_text(json.dumps({"vision":{"api_key":"private-secret-should-not-appear"}}))
    root=tmp_path/"not-created"
    assert main(["--data-dir",str(root),"integration-check","--file",str(path)])==2
    captured=capsys.readouterr()
    assert "private-secret" not in captured.out+captured.err
    assert json.loads(captured.out)["fields"][0]["path"]=="vision.api_key"
    assert not root.exists()


def test_cli_success_only_means_preparation_and_missing_file_is_safe(tmp_path,monkeypatch,capsys):
    path=tmp_path/"preparation.json"
    path.write_text(json.dumps(prepared(tmp_path)))
    monkeypatch.setenv("VSA_VISION_API_KEY","private-secret-vision")
    monkeypatch.setenv("VSA_IMAGE_API_KEY","private-secret-image")
    assert main(["integration-check","--file",str(path)])==0
    report=json.loads(capsys.readouterr().out)
    assert report["preparation_complete"] and not report["live_services_verified"]
    assert main(["integration-check","--file",str(tmp_path/"missing")])==2
    assert json.loads(capsys.readouterr().out)["error"]=="Cannot read preparation JSON"
