import io
import json
import ssl
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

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
        content = json.dumps({
            "structure": "突破前高", "highlight": "收盘已经站上 101。",
            "downside": "若收盘跌回 101，原突破受损。下行可能延续。",
            "upside": "若收盘高于 108，上行结构初步延伸。",
        })
        response = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
        return io.BytesIO(json.dumps(response).encode())

    monkeypatch.setattr(deepseek, "urlopen", send)
    market = deepseek.market_payload(window, check_reference_range(window))
    review = deepseek.request_review(deepseek.DeepSeekConfig("test-credential"), market)
    assert review == deepseek.Review("突破前高", "收盘已经站上 101。",
                                    "若收盘跌回 101，原突破受损。下行可能延续。",
                                    "若收盘高于 108，上行结构初步延伸。")


@pytest.mark.parametrize("highlight", ["", None, "   \n"])
def test_deepseek_accepts_structure_without_a_highlight(highlight, monkeypatch):
    content = json.dumps({"structure": "窄幅震荡", "highlight": highlight, "downside": "下跌", "upside": "上涨"})
    response = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
    monkeypatch.setattr(deepseek, "urlopen", lambda request, timeout: io.BytesIO(json.dumps(response).encode()))
    assert deepseek.request_review(deepseek.DeepSeekConfig("test-credential"), "{}") == deepseek.Review(
        "窄幅震荡", "", "下跌", "上涨",
    )


@pytest.mark.parametrize("invalid", ["action", "references"])
def test_strategy_review_rejects_incompatible_actions_and_unseen_candles(monkeypatch, invalid):
    candles = from_closes((100, 95, 110))
    window = candles[:2]
    market = deepseek.market_payload(window, (), position=deepseek.Position.SHORT)
    assessment = {
        "action": "持有空单",
        "reason": "下跌延续。",
        "references": [{"time": deepseek.candle_time(window[-1]), "field": "收"}],
    }
    if invalid == "action":
        assessment["action"] = "开多"
    else:
        assessment["references"][0]["time"] = deepseek.candle_time(candles[-1])
    content = json.dumps({
        "structure": "继续下跌", "downside": "跌势延续", "upside": "观察反弹",
        "assessment": assessment,
    })
    response = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
    monkeypatch.setattr(deepseek, "urlopen", lambda request, timeout: io.BytesIO(json.dumps(response).encode()))
    with pytest.raises(deepseek.DeepSeekError, match="未通过核对"):
        deepseek.request_review(deepseek.DeepSeekConfig("test-credential"), market)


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
    monkeypatch.delenv("DEEPSEEK_PROXY_MODE", raising=False)
    path = tmp_path / ".env"
    path.write_text("DEEPSEEK_API_KEY=file-key\nDEEPSEEK_MODEL=deepseek-v4-pro\nDEEPSEEK_PROXY_MODE=direct\n",
                    encoding="utf-8")
    assert deepseek.read_config(path) == deepseek.DeepSeekConfig("file-key", "deepseek-v4-pro", "direct")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "process-key")
    monkeypatch.setenv("DEEPSEEK_PROXY_MODE", "system")
    config = deepseek.read_config(path)
    assert config.api_key == "process-key"
    assert config.proxy_mode == "system"
    assert "process-key" not in repr(config)


def test_direct_connection_bypasses_proxy_and_reports_tls_failure_without_raw_error(monkeypatch):
    def tls_failure(request, timeout):
        raise URLError(ssl.SSLEOFError("raw diagnostic"))

    def direct_opener(handler):
        assert handler.proxies == {}
        return SimpleNamespace(open=tls_failure)

    monkeypatch.setattr(deepseek, "build_opener", direct_opener)
    monkeypatch.setattr(deepseek, "urlopen", lambda *args, **kwargs: pytest.fail("used system connection"))
    with pytest.raises(deepseek.DeepSeekError, match="TLS 连接失败（直连）") as exc:
        deepseek.request_review(deepseek.DeepSeekConfig("test-credential", proxy_mode="direct"), "{}")
    assert "raw diagnostic" not in str(exc.value)
