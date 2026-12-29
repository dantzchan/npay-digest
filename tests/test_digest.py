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


def test_find_posts():
    page = '''<a href="/hotdeal/741430733?page=1">[네이버페이] 2026-12-26 일일적립</a>
              <a href="https://www.dogdrip.net/741712827">[G마켓] 귤</a>
              <a href="https://www.dogdrip.net/741430733">[네이버페이] 2026-12-26 일일적립</a>'''
    src = {"post_id_regex": r'dogdrip\.net/(?:hotdeal/)?(\d{6,})(?:[?#/]|$)',
           "title_keywords": ["네이버페이"], "post_url_template": "https://www.dogdrip.net/hotdeal/{id}"}
    posts = nd.find_posts(page, "https://www.dogdrip.net/", src)
    assert posts == [("741430733", "https://www.dogdrip.net/hotdeal/741430733",
                      "[네이버페이] 2026-12-26 일일적립")]


def links_from(body, title, today):
    lines = nd.content_to_lines(BeautifulSoup(body, "html.parser"))
    pdate = nd.parse_title_date(title)
    totals = {}
    nd.add_total(totals, pdate, title, lines)
    return nd.extract_links(lines, "t", ALLOW, today, pdate), totals


# 12/29 이토랜드 글과 같은 구성 (첫 링크는 사이트 경유 주소로 감싼 경우를 가정)
TODAY = """<p>클릭적립 합계 3원</p>
<p><a href="https://etoland.co.kr/link?x=1">https://campaign2.naver.com/npay/v2/click-point/?eventId=pointdraw_benefit_261229</a></p>
<p><a href="https://ofw.adison.co/u/naverpay/ads/1044636">https://ofw.adison.co/u/naverpay/ads/1044636</a></p>
<p>https://ofw.adison.co/u/naverpay/ads/1313814</p>
<p>라이브 예고 적립 9원</p><p>https://external-token.pay.naver.com/entry/pincrux?gd=ab8e</p>
<p>일일적립</p><p>운세 (1원, 자정 초기화)</p><p>https://ofw.adison.co/u/naverpay/ads/730013</p>"""
CFG = nd.yaml.safe_load((Path(__file__).parents[1] / "config.yaml").read_text(encoding="utf-8"))
D29 = dt.date(2026, 12, 29)


def digest(today=D29):
    links, totals = links_from(TODAY, "2026-12-29 일일적립, 클릭 3원", "2026-12-29")
    state = {}
    nd.merge(state, parse("2026-12-29"), "2026-12-29")      # 12/26 글을 오늘 처음 본 상황
    nd.merge(state, links, "2026-12-29")
    return nd.build_digest(state, CFG, today, totals)


def test_today_vs_old_and_click_section():
    d = digest()
    assert {l.key for l in d["new_clicks"]} == {"click:pointdraw_benefit_261229", "adison:1044636", "adison:1313814"}
    assert len(d["old_clicks"]) == 3 and d["click_total"] == 3
    tomorrow = digest(dt.date(2026, 12, 30))
    assert tomorrow["new_clicks"] == [] and tomorrow["click_total"] is None


def test_post_date_beats_event_date():
    url = "https://campaign2.naver.com/npay/v2/click-point/?eventId=cr_2026120108_2612_1026"
    links, _ = links_from(f"<p>{url}</p>", "2026-12-21 (월) 적립 링크 68원+@", "2026-12-21")
    state = {}
    nd.merge(state, links, "2026-12-21")
    assert len(nd.build_digest(state, CFG, dt.date(2026, 12, 21))["new_clicks"]) == 1


def test_routine_is_exactly_five():
    d = digest()
    assert len(d["routine"]) == 5
    page = nd.render_html(d)
    assert "mycar.naver.com" in page and "insurance.pay.naver.com" in page
    assert "branddraw" not in page and "730013" not in page and "오늘 클릭적립 3원" in page


def test_dates_and_totals():
    ref = D29
    assert nd.parse_title_date("[네이버페이] 2026-12-26 일일적립") == "2026-12-26"
    assert nd.parse_title_date("[네이버페이] 12/11(금) 적립 69원+@", ref) == "2026-12-11"
    assert nd.parse_title_date("12월 10일(목) 적립", ref) == "2026-12-10"
    assert nd.parse_title_date("12월 31일", dt.date(2027, 1, 2)) == "2026-12-31"
    assert nd.parse_title_date("날짜 없음") is None
    assert nd.parse_total("일일적립, 클릭적립 28원") == 28 and nd.parse_total("일일적립, 클릭 3원") == 3
    totals = {}
    nd.add_total(totals, "2026-12-29", "클릭 3원", [])
    nd.add_total(totals, "2026-12-29", "클릭적립 3원", [])
    assert totals == {"2026-12-29": 3}                      # 두 사이트 같은 글은 더하지 않음


def test_notify_and_message(monkeypatch):
    d = digest()
    assert nd.should_notify(d, {})
    sent = {"last_summary": "2026-12-29", "notified_keys": [l.key for l in d["new_clicks"]]}
    assert not nd.should_notify(d, sent)
    assert nd.should_notify(d, dict(sent, notified_keys=[]))
    monkeypatch.setenv("GITHUB_REPOSITORY", "Me/npay-digest")
    p = nd.build_discord_payload(d, nd.page_link({}))
    assert p["content"] == "💰 **오늘 클릭적립: 3원 (3개)**\nhttps://me.github.io/npay-digest/"


def test_collect_and_run_end_to_end(monkeypatch, tmp_path):
    """이토랜드 목록 → 글 → 디스코드 전송까지 (네트워크는 가짜). 같은 날 재실행은 안 보냄."""
    href = "/b/hotdeal/view/2026-12-29-%EC%9D%BC-9696767?category=x"
    listing = f'<a href="{href}">[네이버페이] 2026-12-29 일일적립, 클릭 3원</a>'
    got, sent = [], []

    def fake_get(self, url, encoding=None):
        got.append(url)
        if "etoland" not in url:
            raise RuntimeError("down")                       # 개드립이 안 열려도 동작해야 함
        return listing if "/list" in url else f"<html><body>{TODAY}</body></html>"

    class R:
        status_code = 204

    monkeypatch.setattr(nd.Fetcher, "get", fake_get)
    monkeypatch.setattr(nd, "today_kst", lambda: D29)
    monkeypatch.setattr(nd.requests, "post", lambda url, **kw: sent.append(kw["json"]["content"]) or R())
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.example/x")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    cfg = str(Path(__file__).parents[1] / "config.yaml")
    args = ["--config", cfg, "--state", str(tmp_path / "s.json"), "--out", str(tmp_path / "site")]
    assert nd.main(args) == 0 and "https://etoland.co.kr" + href in got
    assert len(sent) == 1 and "3원 (3개)" in sent[0]
    assert nd.main(args) == 0 and len(sent) == 1
    assert nd.main(args + ["--force-notify"]) == 0 and len(sent) == 2
