"""특징주 촉매 헤드라인 선택·프롬프트 포함."""

from market_brief import (
    build_featured_context,
    select_mover_news_targets,
)


def _row(name, change):
    return {"name": name, "price": 100, "change_pct": change, "volume_ratio": 110}


def test_large_movers_are_selected_first():
    tsla = _row("Tesla", -10.36)
    msft = _row("Microsoft", 1.9)
    nvda = _row("NVIDIA", -5.72)
    movers = {
        "us_losers": [("TSLA", tsla), ("NVDA", nvda)],
        "us_gainers": [("MSFT", msft)],
        "kr_losers": [],
        "kr_gainers": [],
    }
    tickers = [t for t, _ in select_mover_news_targets(movers)]
    assert tickers[0] == "TSLA"
    assert "NVDA" in tickers
    assert "MSFT" in tickers


def test_featured_context_keeps_catalyst_headline():
    tsla = _row("Tesla", -10.36)
    tsla["headlines"] = ["Tesla falls after SpaceX merger talks collapse — Reuters"]
    text = build_featured_context(
        {},
        brief_type="us_close",
        movers={"us_losers": [("TSLA", tsla)], "us_gainers": []},
    )
    assert "SpaceX merger" in text
    assert "데이터상 원인 불명확으로 두지 말 것" in text


def test_missing_headline_marks_only_that_name():
    tsla = _row("Tesla", -10.36)
    tsla["headlines"] = []
    text = build_featured_context(
        {},
        brief_type="us_close",
        movers={"us_losers": [("TSLA", tsla)]},
    )
    assert "촉매 헤드라인: 없음" in text
