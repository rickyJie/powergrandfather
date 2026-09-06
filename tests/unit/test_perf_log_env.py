"""The perf switch is easy to misspell and silent when you do.

`CSM_PERP_LOG=1` cost a full day of client failure records on 2026-09-04:
the middleware never installed, and `/api/clientperf` kept answering 200
while dropping every batch. `misspelled_perf_env` is what lets boot say so.
"""
import os

import pytest
from csm.core.perf_log import misspelled_perf_env, perf_enabled


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Start from a clean slate.

    Not optional here: a test session launched from a CSM-spawned shell
    INHERITS the backend's environment, typo included, so these tests would
    otherwise read the very variable they exist to detect.
    """
    for key in [k for k in os.environ if k.startswith("CSM_PER") or k.startswith("CSM_PRE")]:
        monkeypatch.delenv(key, raising=False)


def test_the_real_name_enables_it(monkeypatch):
    monkeypatch.setenv("CSM_PERF_LOG", "1")
    assert perf_enabled() is True
    assert misspelled_perf_env() is None


def test_only_the_literal_1_counts(monkeypatch):
    monkeypatch.setenv("CSM_PERF_LOG", "true")
    assert perf_enabled() is False


@pytest.mark.parametrize("typo", ["CSM_PERP_LOG", "CSM_PREF_LOG", "CSM_PEFR_LOG"])
def test_a_near_miss_name_is_reported_as_the_likely_typo(monkeypatch, typo):
    monkeypatch.setenv(typo, "1")
    assert perf_enabled() is False
    assert misspelled_perf_env() == typo


def test_an_unrelated_csm_var_is_not_flagged(monkeypatch):
    monkeypatch.setenv("CSM_HOST", "0.0.0.0")
    monkeypatch.setenv("CSM_DB_PATH", "/tmp/x.db")
    assert misspelled_perf_env() is None
