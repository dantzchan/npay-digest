#!/usr/bin/env python3
"""네이버페이 일일 적립 링크 수집기 (npay-digest)

커뮤니티에 매일 올라오는 '[네이버페이] 일일적립' 류 글에서 적립 링크를 모아
- 오늘 새로 뜬 클릭적립
- 최근 며칠간의 클릭적립
- 매일 하는 고정 루틴(일일적립)
으로 정리해 HTML/Markdown 으로 출력하고, 원하면 텔레그램·디스코드로 보낸다.

※ 링크를 모으기만 한다. 로그인·자동 클릭 등으로 적립을 대신 받지는 않는다.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import requests
import yaml
from bs4 import BeautifulSoup

KST = dt.timezone(dt.timedelta(hours=9))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
URL_RE = re.compile(r"https?://[^\s<>\"'()\[\]{}]+")
AMOUNT_RE = re.compile(r"(\d[\d,]*)\s*원")
RESET_RE = re.compile(r"(자정|\d{1,2}\s*시|\d{1,2}:\d{2})")
LABEL_STOPWORDS = {"링크", "바로가기", "클릭", "여기", "Link"}
KIND_NAMES = {"click": "클릭적립", "ad": "광고 적립", "daily": "일일 루틴"}


# ───────────────────────── 모델 ─────────────────────────
@dataclass
class Link:
    key: str
    url: str
    kind: str              # click | ad | daily
    label: str = ""
    amount: int | None = None
    reset: str | None = None
    event_date: str | None = None   # eventId 에서 추출한 날짜(YYYY-MM-DD)
    source: str = ""
    first_seen: str = ""
    last_seen: str = ""


def today_kst() -> dt.date:
    return dt.datetime.now(KST).date()


# ───────────────────────── 링크 분류 ─────────────────────────
def clean_url(u: str) -> str:
    u = html.unescape(u.strip()).rstrip(".,;:!?…>")
    return u


def is_allowed(u: str, allow_suffixes: list[str]) -> bool:
    p = urlparse(u)
    if p.scheme not in ("http", "https") or "…" in u or u.endswith("..."):
        return False
    host = p.netloc.lower().split(":")[0]
    return any(host == s or host.endswith("." + s) for s in allow_suffixes)


def parse_event_date(event_id: str) -> str | None:
    for pat, fmt in ((r"(20\d{6})", "%Y%m%d"), (r"(?<!\d)(\d{6})(?!\d)", "%y%m%d")):
        for m in re.finditer(pat, event_id):
            try:
                return dt.datetime.strptime(m.group(1), fmt).date().isoformat()
            except ValueError:
                continue
    return None


def classify(u: str) -> tuple[str, str, str | None]:
    """(kind, dedupe key, event_date)"""
    p = urlparse(u)
    host = p.netloc.lower()
    q = parse_qs(p.query)
    if host == "campaign2.naver.com" and "click-point" in p.path:
        eid = (q.get("eventId") or [""])[0]
        return "click", f"click:{eid or u}", parse_event_date(eid) if eid else None
    if host.endswith("adison.co"):
        m = re.search(r"/ads/(\d+)", p.path)
        return "ad", f"adison:{m.group(1) if m else u}", None
    if host == "external-token.pay.naver.com":
        return "ad", f"ext:{u}", None
    norm = f"{host}{p.path.rstrip('/')}"
    if q:
        norm += "?" + urlencode(sorted((k, v[0]) for k, v in q.items()))
    return "daily", f"url:{norm}", None


# ───────────────────────── 파싱 ─────────────────────────
def content_to_lines(content) -> list[str]:
    """본문 요소 → 줄 목록. <a> 는 'anchor텍스트 URL' 형태로 펼친다."""
    for br in content.find_all("br"):
        br.replace_with("\n")
    for a in content.find_all("a", href=True):
        href = a["href"].strip()
        text = a.get_text(" ", strip=True)
        if not text or text.startswith("http") or text in href:
            rep = href
        else:
            rep = f"{text} {href}"
        a.replace_with(f" {rep} ")
    lines = []
    for raw in content.get_text("\n").splitlines():
        line = re.sub(r"[ \t\u00a0]+", " ", raw).strip()
        if line:
            lines.append(line)
    return lines


def extract_links(lines: list[str], source: str, allow: list[str], today: str) -> list[Link]:
    out: list[Link] = []
    prev_text = ""
    for line in lines:
        urls = URL_RE.findall(line)
        if not urls:
            prev_text = line
            continue
        rest = URL_RE.sub(" ", line)
        rest = re.sub(r"\s+", " ", rest).strip(" -:|·→>")
        label = rest or prev_text
        prev_text = ""            # 앞 줄 라벨은 바로 다음 링크 한 번만 사용
        if "합계" in label or label in LABEL_STOPWORDS:
            label = ""            # '클릭적립 합계 28원' 같은 섹션 제목은 개별 라벨이 아님
        for raw in urls:
            u = clean_url(raw)
            if not is_allowed(u, allow):
                continue
            kind, key, edate = classify(u)
            am = AMOUNT_RE.search(label)
            rs = RESET_RE.search(label)
            out.append(Link(
                key=key, url=u, kind=kind, label=label[:80],
                amount=int(am.group(1).replace(",", "")) if am else None,
                reset=rs.group(1).replace(" ", "") if rs else None,
                event_date=edate, source=source, first_seen=today, last_seen=today,
            ))
    return out


def find_content(soup: BeautifulSoup, selectors: list[str]):
    for sel in selectors:
        el = soup.select_one(sel)
        if el:
            return el
    return soup.body or soup


def find_posts(list_html: str, base: str, src: dict) -> list[tuple[str, str, str]]:
    soup = BeautifulSoup(list_html, "html.parser")
    id_re = re.compile(src["post_id_regex"])
    keywords = src.get("title_keywords", [])
    seen, posts = set(), []
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a["href"])
        m = id_re.search(href)
        if not m:
            continue
        title = a.get_text(" ", strip=True) or a.get("title", "")
        if keywords and not any(k in title for k in keywords):
            continue
        pid = m.group(1)
        if pid in seen:
            continue
        seen.add(pid)
        posts.append((pid, src["post_url_template"].format(id=pid), title))
    return posts[: src.get("max_posts", 5)]


# ───────────────────────── 수집 ─────────────────────────
class Fetcher:
    def __init__(self, delay: float = 1.5):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"})
        self.delay = delay
        self._last = 0.0

    def get(self, url: str, encoding: str | None = None) -> str:
        wait = self.delay - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        r = self.s.get(url, timeout=20)
        self._last = time.time()
        r.raise_for_status()
        if encoding:
            r.encoding = encoding
        elif not r.encoding or r.encoding.lower() == "iso-8859-1":
            r.encoding = r.apparent_encoding
        return r.text


TITLE_DATE_RE = re.compile(r"(20\d{2})[-./](\d{1,2})[-./](\d{1,2})")


def post_info(key: str, title: str, url: str, today: str) -> dict:
    """글 제목에서 날짜·적립 금액(예: '2026-12-26 일일적립, 클릭적립 28원')을 뽑는다."""
    m = TITLE_DATE_RE.search(title)
    date = today
    if m:
        try:
            date = dt.date(int(m[1]), int(m[2]), int(m[3])).isoformat()
        except ValueError:
            pass
    am = AMOUNT_RE.search(title)
    return {"key": key, "title": title[:120], "url": url, "date": date,
            "amount": int(am.group(1).replace(",", "")) if am else None,
            "first_seen": today}


def collect(cfg: dict, today: str, fetcher: Fetcher) -> tuple[list[Link], list[str], list[dict]]:
    allow = cfg["allow_domains"]
    links: list[Link] = []
    errors: list[str] = []
    post_list: list[dict] = []
    for src in cfg["sources"]:
        if not src.get("enabled", True):
            continue
        posts: list[tuple[str, str, str]] = []
        for lu in src["list_urls"]:
            try:
                posts += find_posts(fetcher.get(lu, src.get("encoding")), lu, src)
            except Exception as e:  # noqa: BLE001
                errors.append(f"[{src['name']}] 목록 실패 {lu}: {e}")
        uniq = {p[0]: p for p in posts}
        for pid, url, title in list(uniq.values())[: src.get("max_posts", 5)]:
            try:
                soup = BeautifulSoup(fetcher.get(url, src.get("encoding")), "html.parser")
                content = find_content(soup, src.get("content_selectors", []))
                found = extract_links(content_to_lines(content), f"{src['name']}:{pid}", allow, today)
                links += found
                post_list.append(post_info(f"{src['name']}:{pid}", title, url, today))
                print(f"  - {title[:50]} → 링크 {len(found)}개", file=sys.stderr)
            except Exception as e:  # noqa: BLE001
                errors.append(f"[{src['name']}] 글 실패 {url}: {e}")
    return links, errors, post_list


# ───────────────────────── 상태 ─────────────────────────
def load_state(path: Path) -> dict[str, Link]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {k: Link(**v) for k, v in data.get("links", {}).items()}


def load_posts(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8")).get("posts", {})


def merge_posts(posts: dict[str, dict], found: list[dict]) -> None:
    for p in found:
        old = posts.get(p["key"])
        posts[p["key"]] = dict(p, first_seen=old["first_seen"]) if old else p


def merge(state: dict[str, Link], found: list[Link], today: str) -> list[Link]:
    """state 를 갱신하고, 오늘 처음 본 링크 목록을 돌려준다."""
    new: list[Link] = []
    for ln in found:
        old = state.get(ln.key)
        if old is None:
            state[ln.key] = ln
            new.append(ln)
            continue
        old.last_seen = today
        old.url = ln.url
        if ln.label and not old.label:
            old.label = ln.label
        old.amount = old.amount if old.amount is not None else ln.amount
        old.reset = old.reset or ln.reset
    return new


def prune(state: dict[str, Link], today: dt.date, keep_days: int,
          posts: dict[str, dict] | None = None) -> None:
    cutoff = (today - dt.timedelta(days=keep_days)).isoformat()
    for k in [k for k, v in state.items() if v.last_seen < cutoff]:
        del state[k]
    if posts is not None:
        for k in [k for k, v in posts.items() if v["date"] < cutoff]:
            del posts[k]


def save_state(path: Path, state: dict[str, Link], posts: dict[str, dict] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"updated": dt.datetime.now(KST).isoformat(timespec="seconds"),
            "links": {k: asdict(v) for k, v in sorted(state.items())},
            "posts": dict(sorted((posts or {}).items()))}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


# ───────────────────────── 정리 ─────────────────────────
def build_digest(state: dict[str, Link], cfg: dict, today: dt.date,
                 posts: dict[str, dict] | None = None) -> dict:
    t = today.isoformat()
    recent_cut = (today - dt.timedelta(days=cfg.get("recent_days", 3))).isoformat()

    def recent(l: Link) -> bool:
        return (l.event_date or l.first_seen) >= recent_cut

    clicks = [l for l in state.values() if l.kind == "click" and recent(l)]
    clicks.sort(key=lambda l: (l.first_seen != t, -(int((l.event_date or "0").replace("-", "")))))
    new_clicks = [l for l in clicks if l.first_seen == t]
    old_clicks = [l for l in clicks if l.first_seen != t]

    # 고정 루틴: config 의 목록 + 최근에 계속 보이는 광고/방문 링크
    routine: dict[str, Link] = {}
    for item in cfg.get("daily_routine", []):
        kind, key, _ = classify(item["url"])
        routine[key] = Link(key=key, url=item["url"], kind="daily", label=item.get("label", ""),
                            amount=item.get("amount"), reset=item.get("reset"), source="config")
    live_cut = (today - dt.timedelta(days=cfg.get("routine_days", 2))).isoformat()
    for l in state.values() if cfg.get("routine_from_posts", True) else []:
        if l.kind in ("ad", "daily") and l.last_seen >= live_cut and l.key not in routine:
            routine[l.key] = l
    # 일일적립 금액: 클릭적립은 가장 최근 글 제목에 적힌 합계(없으면 링크별 금액 합),
    # 광고·방문은 링크별로 확인된 금액의 합. 금액을 모르는 링크가 있으면 '+@'.
    routine_list = list(routine.values())
    latest = None
    for p in (posts or {}).values():
        if p.get("date", "") >= recent_cut and (latest is None or
                                               (p["date"], p["key"]) > (latest["date"], latest["key"])):
            latest = p
    click_sum = sum(l.amount or 0 for l in new_clicks + old_clicks)
    click_amount = latest["amount"] if latest and latest.get("amount") is not None else click_sum
    routine_amount = sum(l.amount or 0 for l in routine_list)
    unknown = any(l.amount is None for l in routine_list)
    if not (latest and latest.get("amount") is not None):
        unknown = unknown or any(l.amount is None for l in new_clicks + old_clicks)
    return {
        "date": t,
        "new_clicks": new_clicks,
        "old_clicks": old_clicks,
        "routine": routine_list,
        "click_total": click_amount,
        "routine_total": routine_amount,
        "daily_total": click_amount + routine_amount,
        "amount_more": unknown,
        "latest_post": latest,
    }


def won(n: int, more: bool = False) -> str:
    return f"{n:,}원" + ("+@" if more else "")


def link_title(l: Link) -> str:
    if l.label:
        # 메타(금액·초기화)는 따로 표시하므로 라벨 속 괄호 설명은 제거
        t = re.sub(r"\s*\([^)]*(?:원|초기화)[^)]*\)", "", l.label).strip()
        return t or l.label
    if l.kind == "click":
        return "클릭적립 " + l.key.split(":", 1)[1]
    return urlparse(l.url).netloc


def meta(l: Link) -> str:
    bits = []
    if l.amount is not None:
        bits.append(f"{l.amount}원")
    if l.reset:
        bits.append(f"{l.reset} 초기화")
    if l.event_date:
        bits.append(f"이벤트 {l.event_date[5:]}")
    return " · ".join(bits)


# ───────────────────────── 출력 ─────────────────────────
def render_markdown(d: dict) -> str:
    out = [f"# 네이버페이 적립 정리 — {d['date']}", ""]

    def section(title: str, items: list[Link]):
        out.append(f"## {title} ({len(items)})")
        if not items:
            out.append("- (없음)")
        for l in items:
            m = meta(l)
            out.append(f"- {link_title(l)}{f' ({m})' if m else ''}\n  {l.url}")
        out.append("")

    section("🆕 오늘 새로 뜬 클릭적립", d["new_clicks"])
    section("🕑 최근 클릭적립 (아직 될 수도 있음)", d["old_clicks"])
    section("📅 일일 루틴", d["routine"])
    out.append("> 링크로 적립이 안 되면 네이버페이 앱 → 포인트 → 즉시적립에서 직접 받으세요.")
    return "\n".join(out)


HTML_TMPL = """<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>네이버페이 적립 {date}</title>
<style>
:root{{--bg:#f6f7f9;--card:#fff;--ink:#1b1d21;--sub:#6b7280;--acc:#03c75a;--line:#e5e7eb}}
@media (prefers-color-scheme:dark){{:root{{--bg:#111315;--card:#1b1e22;--ink:#eceef1;--sub:#9aa1ab;--line:#2a2e34}}}}
*{{box-sizing:border-box}}body{{margin:0;font-family:-apple-system,"Pretendard","Apple SD Gothic Neo","Noto Sans KR",sans-serif;background:var(--bg);color:var(--ink)}}
main{{max-width:640px;margin:0 auto;padding:20px 16px 60px}}
h1{{font-size:20px;margin:0 0 4px}}.sub{{color:var(--sub);font-size:13px;margin-bottom:18px}}
section{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:6px 0;margin:14px 0}}
h2{{font-size:15px;margin:10px 16px;display:flex;justify-content:space-between;align-items:center}}
button{{border:0;background:var(--acc);color:#fff;border-radius:8px;padding:6px 10px;font-size:13px;cursor:pointer}}
ul{{list-style:none;margin:0;padding:0}}li{{display:flex;gap:10px;align-items:center;padding:10px 16px;border-top:1px solid var(--line)}}
li a{{color:inherit;text-decoration:none;flex:1;min-width:0}}li .t{{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
li .m{{color:var(--sub);font-size:12px}}li.done{{opacity:.4}}input{{width:18px;height:18px;accent-color:var(--acc)}}
.empty{{padding:10px 16px;color:var(--sub);font-size:14px}}.note{{color:var(--sub);font-size:12px;line-height:1.6}}
</style></head><body><main>
<h1>네이버페이 적립 정리</h1>
<div class="sub">{date} · 오늘 적립 가능 약 {total} · 생성 {generated}</div>
{sections}
{archive}<p class="note">‘전부 열기’는 브라우저 팝업 차단을 이 페이지에서 허용해야 여러 탭이 열립니다.<br>
링크로 적립이 안 되면 네이버페이 앱 → 포인트 → 즉시적립에서 직접 받으세요.</p>
</main>
<script>
const DAY="{date}";
function load(){{try{{return JSON.parse(localStorage.getItem("npay:"+DAY)||"{{}}")}}catch(e){{return {{}}}}}}
function save(s){{try{{localStorage.setItem("npay:"+DAY,JSON.stringify(s))}}catch(e){{}}}}
let st=load();
function mark(li,on){{li.classList.toggle("done",on);li.querySelector("input").checked=on}}
document.querySelectorAll("li[data-k]").forEach(li=>{{
  const k=li.dataset.k;mark(li,!!st[k]);
  li.querySelector("input").addEventListener("change",e=>{{st[k]=e.target.checked;save(st);mark(li,e.target.checked)}});
  li.querySelector("a").addEventListener("click",()=>{{st[k]=true;save(st);mark(li,true)}});
}});
document.querySelectorAll("button[data-open]").forEach(b=>b.addEventListener("click",()=>{{
  b.closest("section").querySelectorAll("li[data-k]:not(.done)").forEach(li=>{{
    window.open(li.querySelector("a").href,"_blank");st[li.dataset.k]=true;mark(li,true)}});save(st);
}}));
</script></body></html>"""


def render_html(d: dict, past_days: list[str] | None = None, prefix: str = "daily/") -> str:
    def section(title: str, items: list[Link]) -> str:
        btn = '<button data-open>전부 열기</button>' if items else ""
        if not items:
            body = '<div class="empty">없음</div>'
        else:
            lis = []
            for l in items:
                lis.append(
                    f'<li data-k="{html.escape(l.key)}"><input type="checkbox" aria-label="완료">'
                    f'<a href="{html.escape(l.url)}" target="_blank" rel="noopener noreferrer">'
                    f'<span class="t">{html.escape(link_title(l))}</span>'
                    f'<span class="m">{html.escape(meta(l))}</span></a></li>')
            body = "<ul>" + "".join(lis) + "</ul>"
        return f"<section><h2><span>{title} · {len(items)}</span>{btn}</h2>{body}</section>"

    sections = "".join([
        section("🆕 오늘 새로 뜬 클릭적립", d["new_clicks"]),
        section("🕑 최근 클릭적립", d["old_clicks"]),
        section("📅 일일 루틴", d["routine"]),
    ])
    archive = ""
    if past_days:
        links = " · ".join(f'<a href="{prefix}{x}.html">{x[5:]}</a>' for x in past_days)
        archive = f'<p class="note">지난 기록: {links}</p>'
    return HTML_TMPL.format(date=d["date"], total=won(d["daily_total"], d["amount_more"]),
                            sections=sections, archive=archive,
                            generated=dt.datetime.now(KST).strftime("%H:%M"))


def should_notify(d: dict, always: bool, name: str) -> bool:
    if d["new_clicks"] or always:
        return True
    print(f"{name}: 새 클릭적립 없음 → 전송 생략", file=sys.stderr)
    return False


def _md_escape(t: str) -> str:
    return re.sub(r"([\\\[\]()*_~`>|])", r"\\\1", t)


def build_discord_payload(d: dict, page_url: str | None, always: bool) -> dict:
    """디스코드: 일일적립 금액 + 정리 페이지 바로가기만 짧게 보낸다."""
    lp = d.get("latest_post")
    click_note = f" ({lp['date'][5:].replace('-', '/')} 글 기준)" if lp and lp.get("amount") is not None else ""
    lines = [
        f"**오늘 적립 가능 약 {won(d['daily_total'], d['amount_more'])}**",
        f"클릭적립 {won(d['click_total'])}{click_note} · 광고·방문 {won(d['routine_total'])}",
    ]
    if d["new_clicks"]:
        lines.append(f"🆕 새 클릭적립 {len(d['new_clicks'])}개")
    elif always:
        lines.append("🆕 새 클릭적립은 아직 없음")
    if page_url:
        lines.append(f"\n👉 [정리 페이지 바로가기]({page_url})")

    embed = {
        "title": f"네이버페이 적립 정리 — {d['date']}",
        "description": "\n".join(lines),
        "color": 0x03C75A,
        "footer": {"text": "적립이 안 되면 네이버페이 → 포인트 → 즉시적립"},
    }
    if page_url:
        embed["url"] = page_url
    return {"username": "네이버페이 적립", "embeds": [embed], "allowed_mentions": {"parse": []}}


def send_discord(d: dict, page_url: str | None, always: bool) -> None:
    hook = os.getenv("DISCORD_WEBHOOK_URL")
    if not hook or not should_notify(d, always, "디스코드"):
        return
    r = requests.post(hook, json=build_discord_payload(d, page_url, always), timeout=20)
    r.raise_for_status()
    print("디스코드 전송 완료", file=sys.stderr)


def send_telegram(d: dict, page_url: str | None, always: bool = False) -> None:
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (token and chat) or not should_notify(d, always, "텔레그램"):
        return
    if not d["new_clicks"]:
        lines = [f"<b>네이버페이 적립</b> ({d['date']}) — 새 클릭적립 없음"]
    else:
        lines = [f"<b>🆕 네이버페이 클릭적립 {len(d['new_clicks'])}개</b> ({d['date']})"]
    for l in d["new_clicks"]:
        m = meta(l)
        lines.append(f'• <a href="{html.escape(l.url)}">{html.escape(link_title(l))}</a>'
                     + (f" — {html.escape(m)}" if m else ""))
    if page_url:
        lines.append(f'\n<a href="{html.escape(page_url)}">전체 목록 보기</a>')
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=20, data={
        "chat_id": chat, "text": "\n".join(lines), "parse_mode": "HTML",
        "disable_web_page_preview": "true"})
    r.raise_for_status()


# ───────────────────────── main ─────────────────────────
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="네이버페이 적립 링크 일일 정리")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--state", default="data/state.json")
    ap.add_argument("--out", default="site")
    ap.add_argument("--from-file", nargs="*", help="저장해 둔 글 HTML 로 오프라인 실행(테스트용)")
    ap.add_argument("--no-notify", "--no-telegram", dest="no_notify", action="store_true",
                    help="텔레그램·디스코드 알림 끄기")
    args = ap.parse_args(argv)

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    today = today_kst()
    t = today.isoformat()

    if args.from_file:
        found = []
        for f in args.from_file:
            soup = BeautifulSoup(Path(f).read_text(encoding="utf-8"), "html.parser")
            content = find_content(soup, cfg["sources"][0].get("content_selectors", []))
            found += extract_links(content_to_lines(content), f"file:{Path(f).name}",
                                   cfg["allow_domains"], t)
        errors: list[str] = []
        found_posts: list[dict] = []
    else:
        found, errors, found_posts = collect(cfg, t, Fetcher(cfg.get("request_delay", 1.5)))

    state_path = Path(args.state)
    state = load_state(state_path)
    posts = load_posts(state_path)
    new = merge(state, found, t)
    merge_posts(posts, found_posts)
    prune(state, today, cfg.get("keep_days", 30), posts)
    save_state(state_path, state, posts)

    d = build_digest(state, cfg, today, posts)
    out = Path(args.out)
    (out / "daily").mkdir(parents=True, exist_ok=True)
    # 지난 기록(site/daily 는 워크플로가 커밋해 두므로 다음 실행에도 남는다)
    past = sorted((f.stem for f in (out / "daily").glob("20??-??-??.html") if f.stem < t),
                  reverse=True)[:7]
    (out / "index.html").write_text(render_html(d, past, "daily/"), encoding="utf-8")
    (out / "daily" / f"{t}.html").write_text(render_html(d, past, ""), encoding="utf-8")
    (out / "daily" / f"{t}.md").write_text(render_markdown(d), encoding="utf-8")

    print(f"수집 {len(found)}개 / 신규 {len(new)}개 / 새 클릭적립 {len(d['new_clicks'])}개", file=sys.stderr)
    for e in errors:
        print("⚠️ " + e, file=sys.stderr)

    if not args.no_notify:
        always = bool(cfg.get("notify_always", False))
        for name, fn in (("텔레그램", send_telegram), ("디스코드", send_discord)):
            try:
                fn(d, cfg.get("page_url") or None, always)
            except Exception as e:  # noqa: BLE001
                print(f"⚠️ {name} 실패: {e}", file=sys.stderr)

    # 소스가 전부 실패하면 워크플로가 알 수 있도록 실패 코드
    return 1 if errors and not found else 0


if __name__ == "__main__":
    sys.exit(main())
