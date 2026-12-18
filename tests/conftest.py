import pytest


@pytest.fixture(autouse=True)
def silence_desktop_notifications(monkeypatch):
    monkeypatch.setenv('VSA_DESKTOP_NOTIFY_ENABLED','0')


@pytest.fixture(autouse=True)
def isolate_account_navigation_batches(tmp_path,monkeypatch):
    from visual_style_agent import browser_session

    monkeypatch.setattr(browser_session,'navigation_batch_root',lambda:tmp_path/'navigation-batches')


@pytest.fixture(autouse=True)
def daytime_account_clock(monkeypatch):
    # 账号 0～7 点静默按北京时间判断；其他用例固定在白天，避免在夜间跑 CI 时误触静默。
    # 日期不变，所以每日页数仍按真实日期累计。静默与每日上限的用例（test_p2_fixes）会换回真实时钟。
    from visual_style_agent import browser_session

    real=browser_session.account_clock
    monkeypatch.setattr(browser_session,'account_clock',lambda timestamp:real(timestamp).replace(hour=12))


@pytest.fixture(autouse=True)
def legacy_generation_for_existing_tests(monkeypatch):
    # 旧出图流程默认停用（legacy_generation.py）。删除旧节点之前，存量用例在开关打开时继续覆盖它；
    # 默认停用的行为由 test_p2_fixes 在去掉该变量后验证。
    monkeypatch.setenv('VSA_LEGACY_GENERATION','1')
