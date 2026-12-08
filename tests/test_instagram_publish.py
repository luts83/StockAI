"""인스타 게시 문구·이미지 비율. 네트워크와 토큰은 쓰지 않는다."""
import io

from PIL import Image

from instagram_publish import (
    build_caption,
    get_jpeg,
    parse_tickers,
    png_to_jpeg,
    remember_jpegs,
    forget_batch,
    _graph_error,
)


def test_parse_tickers_dedupes_and_uppercases():
    assert parse_tickers(" tsla, nvda,TSLA ;005930.ks ") == ["TSLA", "NVDA", "005930.KS"]
    assert parse_tickers("") == []


def test_caption_has_disclaimer_and_no_token():
    text = build_caption("TSLA", "BUY", "실적 이후 관망 구간")
    assert "TSLA" in text
    assert "매수 검토" in text
    assert "투자 권유가 아닙니다" in text
    assert "access_token" not in text
    assert len(text) <= 2200


def test_tall_png_becomes_four_by_five_jpeg():
    image = Image.new("RGB", (1080, 1800), (255, 0, 0))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    jpeg = png_to_jpeg(buf.getvalue())
    assert jpeg[:2] == b"\xff\xd8"
    opened = Image.open(io.BytesIO(jpeg))
    assert opened.size == (1080, 1350)


def test_public_url_has_no_access_token():
    image = Image.new("RGB", (1080, 1350), (0, 0, 0))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    urls, batch = remember_jpegs([("a.png", buf.getvalue())])
    try:
        assert urls[0].startswith("https://")
        assert "access_token" not in urls[0]
        assert get_jpeg(batch, "1.jpg")
    finally:
        forget_batch(batch)


def test_graph_error_redacts_token():
    message = _graph_error({
        "error": {
            "code": 190,
            "message": "bad access_token=EAAsecret&x=1",
        }
    })
    assert "EAAsecret" not in message
    assert "redacted" in message
