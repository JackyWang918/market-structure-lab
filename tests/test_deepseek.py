import io
import json
from urllib.error import HTTPError

import pytest

from zec_replay import deepseek
from zec_replay.demo import from_closes
from zec_replay.evidence import check_reference_range


def test_reference_high_is_anchored_before_the_rally_and_close_is_strict():
    candles = from_closes((100,) * 60 + (100,) * 8 + (101, 102, 100, 103))
    (breakout,) = check_reference_range(candles)
    assert breakout.upward and breakout.level == 101
    assert breakout.reference == candles[0]
    assert breakout.first_intrabar == candles[-4]
    assert breakout.first_close == candles[-3]
    assert breakout.closes_back_inside == 1
    assert breakout.latest_close_outside


def test_lower_boundary_touch_without_close_below_is_intrabar_only():
    candles = from_closes((100,) * 60 + (100,) * 11 + (99,))
    (breakout,) = check_reference_range(candles)
    assert not breakout.upward and breakout.level == 99
    assert breakout.first_intrabar == candles[-1]
    assert breakout.first_close is None
    assert not breakout.latest_close_outside


def test_deepseek_sends_only_the_given_market_window_and_returns_the_final_review(monkeypatch):
    candles = from_closes((100,) * 70 + (107, 105, 500))
    window = candles[:72]

    def send(request, timeout):
        assert request.full_url == deepseek.API_URL
        assert request.get_header("Authorization") == "Bearer test-credential"
        body = json.loads(request.data)
        assert body["model"] == "deepseek-flash"
        assert body["response_format"] == {"type": "json_object"}
        assert body["thinking"] == {"type": "disabled"}
        market = json.loads(body["messages"][-1]["content"])
        assert len(market["K线"]) == 72
        assert market["回放截止"] == deepseek.candle_time(window[-1])
        assert market["K线"][-1][4] == 105
        assert market["窗口最高"] == {"时间": deepseek.candle_time(window[-2]), "价格": 108}
        assert market["当前K线"]["高"] == 106
        assert market["前段高低位核对"][0]["前段参考价"] == 101
        content = json.dumps({"structure": "突破前高", "highlight": "收盘已经站上 101。"})
        response = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
        return io.BytesIO(json.dumps(response).encode())

    monkeypatch.setattr(deepseek, "urlopen", send)
    market = deepseek.market_payload(window, check_reference_range(window))
    review = deepseek.request_review(deepseek.DeepSeekConfig("test-credential"), market)
    assert review == deepseek.Review("突破前高", "收盘已经站上 101。")


@pytest.mark.parametrize("highlight", ["", None, "   \n"])
def test_deepseek_accepts_structure_without_a_highlight(highlight, monkeypatch):
    content = json.dumps({"structure": "窄幅震荡", "highlight": highlight})
    response = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
    monkeypatch.setattr(deepseek, "urlopen", lambda request, timeout: io.BytesIO(json.dumps(response).encode()))
    assert deepseek.request_review(deepseek.DeepSeekConfig("test-credential"), "{}") == deepseek.Review("窄幅震荡")


def test_verbose_highlight_is_reduced_to_a_complete_sentence_when_possible():
    first = "反弹后仍守住刚刚突破的价位，最后两根 K 线收盘都在这一参考价上方。"
    result = deepseek.compact_line(first + "复盘内容不需要逐条列出每一根收盘的价格。" * 5, 60)
    assert result == first


def test_blank_key_and_authentication_error_do_not_expose_credentials(monkeypatch):
    def reject(request, timeout):
        raise HTTPError(request.full_url, 401, "test-credential", {}, io.BytesIO())

    monkeypatch.setattr(deepseek, "urlopen", reject)
    with pytest.raises(deepseek.DeepSeekError, match="DEEPSEEK_API_KEY"):
        deepseek.request_review(deepseek.DeepSeekConfig(""), "{}")
    with pytest.raises(deepseek.DeepSeekError, match="未通过认证") as exc:
        deepseek.request_review(deepseek.DeepSeekConfig("test-credential"), "{}")
    assert "test-credential" not in str(exc.value)


def test_config_reads_key_from_project_env_file_and_prefers_process_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_MODEL", raising=False)
    path = tmp_path / ".env"
    path.write_text("DEEPSEEK_API_KEY=file-key\nDEEPSEEK_MODEL=deepseek-v4-pro\n", encoding="utf-8")
    assert deepseek.read_config(path) == deepseek.DeepSeekConfig("file-key", "deepseek-v4-pro")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "process-key")
    config = deepseek.read_config(path)
    assert config.api_key == "process-key"
    assert "process-key" not in repr(config)
