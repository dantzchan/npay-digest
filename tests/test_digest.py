import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import npay_digest as nd  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "post.html"
ALLOW = ["naver.com", "adison.co"]


def parse(today="2026-12-26"):
    soup = BeautifulSoup(FIX.read_text(encoding="utf-8"), "html.parser")
    content = nd.find_content(soup, ["div.xe_content"])
    return nd.extract_links(nd.content_to_lines(content), "t", ALLOW, today)


def test_extract_kinds_and_filtering():
    links = parse()
    keys = [l.key for l in links]
    assert "click:cr_2026122601_2612_0959" in keys
    assert "click:pointdraw_starbucks_261226" in keys
    assert "adison:730013" in keys and "adison:1287751" in keys
    assert not any("daissue" in l.url or "evil" in l.url for l in links)
    assert not any(l.url.endswith("...") for l in links)
    assert all("www.naver.com/" != l.url.split("//")[1] for l in links)  # 메뉴 링크 제외


def test_labels_amounts_reset_dates():
    by = {l.key: l for l in parse()}
    fortune = by["adison:730013"]
    assert fortune.amount == 1 and fortune.reset == "자정" and "운세" in fortune.label
    mode = by["adison:1287751"]
    assert mode.amount == 12 and mode.reset == "8시"
    assert by["click:cr_2026122601_2612_0959"].event_date == "2026-12-26"
    assert by["click:cr_car_261226_1756"].event_date == "2026-12-26"


def test_merge_new_and_digest():
    state = {}
    new1 = nd.merge(state, parse("2026-12-26"), "2026-12-26")
    assert len(new1) == len(state) > 0
    new2 = nd.merge(state, parse("2026-12-27"), "2026-12-27")
    assert new2 == []
    d = nd.build_digest(state, {"recent_days": 3}, dt.date(2026, 12, 27))
    assert d["new_clicks"] == [] and len(d["old_clicks"]) == 3
    html_doc = nd.render_html(d)
    assert "전부 열기" in html_doc and "cr_car_261226_1756" in html_doc
    nd.prune(state, dt.date(2027, 2, 1), 30)
    assert state == {}


def test_find_posts():
    page = '''<a href="/hotdeal/741430733?page=1">[네이버페이] 2026-12-26 일일적립</a>
              <a href="https://www.dogdrip.net/741712827">[G마켓] 귤</a>
              <a href="https://www.dogdrip.net/741430733">[네이버페이] 2026-12-26 일일적립</a>'''
    src = {"post_id_regex": r'dogdrip\.net/(?:hotdeal/)?(\d{6,})(?:[?#/]|$)',
           "title_keywords": ["네이버페이"], "post_url_template": "https://www.dogdrip.net/hotdeal/{id}"}
    posts = nd.find_posts(page, "https://www.dogdrip.net/", src)
    assert posts == [("741430733", "https://www.dogdrip.net/hotdeal/741430733",
                      "[네이버페이] 2026-12-26 일일적립")]


def test_discord_payload_and_send(monkeypatch):
    state = {}
    nd.merge(state, parse("2026-12-28"), "2026-12-28")
    posts = {}
    nd.merge_posts(posts, [nd.post_info("dogdrip:741430733", "[네이버페이] 2026-12-26 일일적립, 클릭적립 28원",
                                        "https://www.dogdrip.net/hotdeal/741430733", "2026-12-28")])
    d = nd.build_digest(state, {"recent_days": 3}, dt.date(2026, 12, 28), posts)
    assert d["click_total"] == 28 and d["daily_total"] == 28 + d["routine_total"]

    p = nd.build_discord_payload(d, "https://x.github.io/npay/", always=False)
    e = p["embeds"][0]
    assert e["url"] == "https://x.github.io/npay/" and p["allowed_mentions"] == {"parse": []}
    assert "fields" not in e                        # 링크 목록 대신 금액 + 페이지 링크만
    assert f"오늘 적립 가능 약 {nd.won(d['daily_total'], d['amount_more'])}" in e["description"]
    assert "클릭적립 28원 (12/26 글 기준)" in e["description"]
    assert "[정리 페이지 바로가기](https://x.github.io/npay/)" in e["description"]
    assert "새 클릭적립 3개" in e["description"]
    assert "바로가기" not in nd.build_discord_payload(d, None, always=True)["embeds"][0]["description"]

    sent = []

    class R:
        def raise_for_status(self): pass

    monkeypatch.setattr(nd.requests, "post", lambda url, **kw: sent.append((url, kw)) or R())
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/1/abc")
    nd.send_discord(d, None, False)
    assert sent and sent[0][0].endswith("/1/abc") and "embeds" in sent[0][1]["json"]

    sent.clear()
    empty = dict(d, new_clicks=[])
    nd.send_discord(empty, None, False)       # 새 클릭적립 없으면 안 보냄
    assert sent == []


def test_post_info_and_prune():
    pi = nd.post_info("k", "[네이버페이] 2026-12-21 (월) 적립 링크 68원+@", "u", "2026-12-28")
    assert pi["date"] == "2026-12-21" and pi["amount"] == 68
    assert nd.post_info("k", "네이버페이 모음", "u", "2026-12-28")["amount"] is None
    posts = {"k": pi}
    nd.prune({}, dt.date(2027, 2, 1), 30, posts)
    assert posts == {}


def test_routine_only_config_when_from_posts_off():
    state = {}
    nd.merge(state, parse("2026-12-28"), "2026-12-28")
    cfg = {"routine_from_posts": False,
           "daily_routine": [{"label": "포인트뽑기", "url": "https://home.pay.naver.com"}]}
    d = nd.build_digest(state, cfg, dt.date(2026, 12, 28))
    assert [l.label for l in d["routine"]] == ["포인트뽑기"]
    assert len(nd.build_digest(state, dict(cfg, routine_from_posts=True), dt.date(2026, 12, 28))["routine"]) > 1


def test_md_escape():
    assert nd._md_escape("[이벤트] a_b") == r"\[이벤트\] a\_b"
