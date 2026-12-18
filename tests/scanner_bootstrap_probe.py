"""Run only by test_scanner_tools_cache.py in a pytest subprocess (#1116): one test that needs the pinned gitleaks.
Its name doesn't match test_*.py, so the suite itself never collects it."""


def test_needs_the_scanner(gitleaks_tools):
    assert gitleaks_tools
