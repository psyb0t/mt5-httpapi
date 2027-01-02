"""The TA sidecar settings: `ta:` is the current block, `wickworks:` and the
WICKWORKS_* variables are deprecated fallbacks that still work and warn."""

import importlib.util
from pathlib import Path

import pytest

from mt5api.config import (
    TA_DEFAULT_TIMEOUT_SECONDS,
    TA_DEFAULT_URL,
    TA_ENGINE_BLOOD_WICKS,
    TA_ENGINE_OFF,
    TA_ENGINE_WICKWORKS,
    ta_settings,
)

CURRENT_URL = "http://20.20.20.1:9000/"
LEGACY_URL = "http://20.20.20.1:7000/"
ENV_URL = "http://10.0.0.1:8000/"


@pytest.mark.parametrize(
    "cfg, environ, expected_url, expected_timeout, deprecated",
    [
        pytest.param({}, {}, TA_DEFAULT_URL, TA_DEFAULT_TIMEOUT_SECONDS, [], id="defaults"),
        pytest.param(
            {"ta": {"url": CURRENT_URL, "timeout": "45s"}},
            {},
            CURRENT_URL,
            45,
            [],
            id="ta block",
        ),
        pytest.param(
            {"wickworks": {"url": LEGACY_URL, "timeout": "20s"}},
            {},
            LEGACY_URL,
            20,
            ["wickworks.url", "wickworks.timeout"],
            id="deprecated wickworks block still works",
        ),
        pytest.param(
            {"ta": {"url": CURRENT_URL}, "wickworks": {"url": LEGACY_URL}},
            {},
            CURRENT_URL,
            TA_DEFAULT_TIMEOUT_SECONDS,
            [],
            id="ta block wins over wickworks block",
        ),
        pytest.param(
            {"ta": {"url": CURRENT_URL}},
            {"TA_URL": ENV_URL, "TA_TIMEOUT": "5s"},
            ENV_URL,
            5,
            [],
            id="TA_ env wins over config",
        ),
        pytest.param(
            {"ta": {"url": CURRENT_URL}},
            {"WICKWORKS_URL": ENV_URL},
            ENV_URL,
            TA_DEFAULT_TIMEOUT_SECONDS,
            ["WICKWORKS_URL"],
            id="deprecated WICKWORKS_ env still works",
        ),
        pytest.param(
            {},
            {"TA_URL": ENV_URL, "WICKWORKS_URL": LEGACY_URL},
            ENV_URL,
            TA_DEFAULT_TIMEOUT_SECONDS,
            [],
            id="TA_URL wins over WICKWORKS_URL",
        ),
    ],
)
def test_ta_url_and_timeout_sources(cfg, environ, expected_url, expected_timeout, deprecated):
    cfg = {**cfg, "ta": {**cfg.get("ta", {}), "engine": TA_ENGINE_BLOOD_WICKS}}

    _, url, timeout, warnings = ta_settings(cfg, environ)

    assert url == expected_url
    assert timeout == expected_timeout
    assert len(warnings) == len(deprecated)
    for name, warning in zip(deprecated, warnings, strict=True):
        assert name in warning and "deprecated" in warning


@pytest.mark.parametrize(
    "ta_block, expected_engine, warns",
    [
        pytest.param({"engine": "blood-wicks"}, TA_ENGINE_BLOOD_WICKS, False, id="blood-wicks"),
        pytest.param({"engine": "OFF"}, TA_ENGINE_OFF, False, id="off, any case"),
        pytest.param({"engine": "wickworks"}, TA_ENGINE_WICKWORKS, True, id="wickworks warns"),
        pytest.param({}, TA_ENGINE_WICKWORKS, True, id="no engine keeps wickworks"),
        pytest.param({"engine": "bloodwicks"}, TA_ENGINE_WICKWORKS, True, id="typo falls back"),
    ],
)
def test_ta_engine(ta_block, expected_engine, warns):
    engine, _, _, warnings = ta_settings({"ta": ta_block}, {})

    assert engine == expected_engine
    assert bool(warnings) is warns


@pytest.mark.parametrize(
    "cfg",
    [
        {},
        {"ta": None},
        {"ta": {"engine": "blood-wicks"}},
        {"ta": {"engine": " Blood-Wicks "}},
        {"ta": {"engine": "off"}},
        {"ta": {"engine": "wickworks"}},
        {"ta": {"engine": "bloodwicks"}},
        {"wickworks": {"url": LEGACY_URL}},
    ],
)
def test_the_compose_generator_picks_the_engine_the_api_calls(cfg):
    """config_helper.py picks the sidecar image and cannot import mt5api, so it
    carries its own copy of the engine rule (ARC9). If the two disagreed, the
    API would answer for one engine while compose ran the other, or none."""
    helper_path = Path(__file__).resolve().parents[1] / "scripts" / "config_helper.py"
    spec = importlib.util.spec_from_file_location("config_helper_ta_parity", helper_path)
    helper = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(helper)

    api_engine, _, _, api_warnings = ta_settings(cfg, {})
    compose_engine, compose_warnings = helper.ta_engine_setting(cfg)

    assert compose_engine == api_engine
    api_engine_warnings = [w for w in api_warnings if "engine" in w]
    assert compose_warnings == api_engine_warnings
