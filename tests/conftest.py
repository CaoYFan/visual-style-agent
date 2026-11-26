import pytest


@pytest.fixture(autouse=True)
def silence_desktop_notifications(monkeypatch):
    monkeypatch.setenv('VSA_DESKTOP_NOTIFY_ENABLED','0')


@pytest.fixture(autouse=True)
def isolate_account_navigation_batches(tmp_path,monkeypatch):
    from visual_style_agent import browser_session

    monkeypatch.setattr(browser_session,'navigation_batch_root',lambda:tmp_path/'navigation-batches')
