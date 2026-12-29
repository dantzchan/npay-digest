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
    post_date: str | None = None    # 링크가 실린 글 제목의 날짜(YYYY-MM-DD)
    source: str = ""
    first_seen: str = ""
    last_seen: str = ""


def today_kst() -> dt.date:
    return dt.datetime.now(KST).date()


TITLE_DATE_RE = re.compile(r"(20\d{2})\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})")


def parse_title_date(title: str) -> str | None:
    m = TITLE_DATE_RE.search(title or "")
    if not m:
        return None
    try:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


def ref_date(l: "Link") -> str:
    """링크가 '언제 것'인지: 이벤트 날짜 > 글 날짜 > 처음 본 날짜"""
    return l.event_date or l.post_date or l.first_seen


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


def extract_links(lines: list[str], source: str, allow: list[str], today: str,
                  post_date: str | None = None) -> list[Link]:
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
                event_date=edate, post_date=post_date, source=source,
                first_seen=today, last_seen=today,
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


def collect(cfg: dict, today: str, fetcher: Fetcher) -> tuple[list[Link], list[str]]:
    allow = cfg["allow_domains"]
    links: list[Link] = []
    errors: list[str] = []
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
                found = extract_links(content_to_lines(content), f"{src['name']}:{pid}", allow, today,
                                      parse_title_date(title))
                links += found
                print(f"  - {title[:50]} → 링크 {len(found)}개", file=sys.stderr)
            except Exception as e:  # noqa: BLE001
                errors.append(f"[{src['name']}] 글 실패 {url}: {e}")
    return links, errors


# ───────────────────────── 상태 ─────────────────────────
def load_state(path: Path) -> tuple[dict[str, Link], dict]:
    if not path.exists():
        return {}, {}
    data = json.loads(path.read_text(encoding="utf-8"))
    fields = Link.__dataclass_fields__.keys()
    links = {k: Link(**{f: v.get(f) for f in fields if f in v}) for k, v in data.get("links", {}).items()}
    return links, data.get("meta", {})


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
        old.post_date = old.post_date or ln.post_date
    return new


def prune(state: dict[str, Link], today: dt.date, keep_days: int) -> None:
    cutoff = (today - dt.timedelta(days=keep_days)).isoformat()
    for k in [k for k, v in state.items() if v.last_seen < cutoff]:
        del state[k]


def save_state(path: Path, state: dict[str, Link], meta_: dict | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"updated": dt.datetime.now(KST).isoformat(timespec="seconds"),
            "meta": meta_ or {},
            "links": {k: asdict(v) for k, v in sorted(state.items())}}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


# ───────────────────────── 정리 ─────────────────────────
def build_digest(state: dict[str, Link], cfg: dict, today: dt.date) -> dict:
    t = today.isoformat()
    recent_cut = (today - dt.timedelta(days=cfg.get("recent_days", 3))).isoformat()

    fresh_cut = (today - dt.timedelta(days=cfg.get("fresh_days", 1))).isoformat()

    clicks = [l for l in state.values() if l.kind == "click" and ref_date(l) >= recent_cut]
    clicks.sort(key=lambda l: ref_date(l), reverse=True)
    # '새 것' = 오늘 처음 봤고 + 이벤트/글 날짜가 fresh_days 이내 (이틀 전 글은 처음 봐도 새 것 아님)
    new_clicks = [l for l in clicks if l.first_seen == t and ref_date(l) >= fresh_cut]
    old_clicks = [l for l in clicks if l not in new_clicks]

    # 고정 루틴: config 의 목록 + 최근에 계속 보이는 광고/방문 링크
    routine: dict[str, Link] = {}
    for item in cfg.get("daily_routine", []):
        kind, key, _ = classify(item["url"])
        routine[key] = Link(key=key, url=item["url"], kind="daily", label=item.get("label", ""),
                            amount=item.get("amount"), reset=item.get("reset"), source="config")
    live_cut = (today - dt.timedelta(days=cfg.get("routine_days", 2))).isoformat()
    for l in state.values():
        if l.kind in ("ad", "daily") and l.last_seen >= live_cut and l.key not in routine:
            routine[l.key] = l
    return {
        "date": t,
        "new_clicks": new_clicks,
        "old_clicks": old_clicks,
        "routine": list(routine.values()),
        "click_total": sum(l.amount or 0 for l in new_clicks + old_clicks),
    }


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
    if l.kind == "click" and (l.event_date or l.post_date):
        bits.append(f"{(l.event_date or l.post_date)[5:].replace('-', '/')}자")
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
<div class="sub">{date} · 클릭적립 합계 약 {total}원 · 생성 {generated}</div>
{sections}
<p class="note">‘전부 열기’는 브라우저 팝업 차단을 이 페이지에서 허용해야 여러 탭이 열립니다.<br>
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


def render_html(d: dict) -> str:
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
    return HTML_TMPL.format(date=d["date"], total=d["click_total"], sections=sections,
                            generated=dt.datetime.now(KST).strftime("%H:%M"))


def notify_mode(d: dict, meta_: dict, cfg: dict) -> str | None:
    """full = 하루 첫 요약(루틴 포함), new = 새 클릭적립만, None = 안 보냄"""
    if cfg.get("notify_always") or (cfg.get("daily_summary", True) and meta_.get("last_summary") != d["date"]):
        return "full"
    return "new" if d["new_clicks"] else None


def _md_escape(t: str) -> str:
    return re.sub(r"([\\\[\]()*_~`>|])", r"\\\1", t)


def _item_lines(items: list[Link], fmt) -> list[str]:
    out = []
    for l in items:
        m = meta(l)
        out.append(fmt(l) + (f" — {m}" if m else ""))
    return out


def _chunks(lines: list[str], limit: int) -> list[str]:
    """줄을 자르지 않고 limit 글자 이하 묶음으로 나눈다."""
    chunks, cur = [], ""
    for ln in lines:
        ln = ln[:limit]
        if cur and len(cur) + 1 + len(ln) > limit:
            chunks.append(cur)
            cur = ln
        else:
            cur = f"{cur}\n{ln}" if cur else ln
    if cur:
        chunks.append(cur)
    return chunks


def _sections(d: dict, mode: str) -> list[tuple[str, list[Link]]]:
    secs = [(f"🆕 새 클릭적립 {len(d['new_clicks'])}개", d["new_clicks"])]
    if mode == "full":
        secs += [(f"🕑 최근 클릭적립 {len(d['old_clicks'])}개", d["old_clicks"]),
                 (f"📅 일일 루틴 {len(d['routine'])}개", d["routine"])]
    return secs


def build_discord_payloads(d: dict, page_url: str | None, mode: str) -> list[dict]:
    fmt = lambda l: f"• [{_md_escape(link_title(l))}]({l.url})"  # noqa: E731
    fields = []
    for name, items in _sections(d, mode):
        if not items:
            if name.startswith("🆕"):
                fields.append({"name": "🆕 새 클릭적립", "value": "새로 올라온 클릭적립 없음"})
            continue
        parts = _chunks(_item_lines(items, fmt), 1024)      # 필드 값 최대 1024자
        for i, part in enumerate(parts):
            fields.append({"name": name if i == 0 else "​", "value": part})

    title = f"네이버페이 적립 — {d['date']}" + ("" if mode == "full" else " (추가)")
    embeds, cur, size = [], [], 0
    for f in fields:                                          # 임베드당 25필드·6000자 제한
        fsz = len(f["name"]) + len(f["value"])
        if cur and (len(cur) >= 25 or size + fsz > 5000):
            embeds.append(cur)
            cur, size = [], 0
        cur.append(f)
        size += fsz
    embeds.append(cur)

    payloads = []
    for i, fs in enumerate(embeds):
        e = {"color": 0x03C75A, "fields": fs}
        if i == 0:
            e["title"] = title
            e["description"] = f"클릭적립 합계 약 {d['click_total']}원"
            if page_url:
                e["url"] = page_url
        if i == len(embeds) - 1:
            e["footer"] = {"text": "적립이 안 되면 네이버페이 → 포인트 → 즉시적립"}
        payloads.append({"username": "네이버페이 적립", "embeds": [e], "allowed_mentions": {"parse": []}})
    return payloads


def send_discord(d: dict, page_url: str | None, mode: str) -> bool:
    hook = (os.getenv("DISCORD_WEBHOOK_URL") or "").strip()
    if not hook:
        print("디스코드: DISCORD_WEBHOOK_URL 이 비어 있음 → 건너뜀 (Secret 이름/값 확인)", file=sys.stderr)
        return False
    for p in build_discord_payloads(d, page_url, mode):
        r = requests.post(hook, json=p, timeout=20)
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
        time.sleep(0.5)
    print(f"디스코드 전송 완료 ({mode})", file=sys.stderr)
    return True


def send_telegram(d: dict, page_url: str | None, mode: str) -> bool:
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return False
    fmt = lambda l: f'• <a href="{html.escape(l.url)}">{html.escape(link_title(l))}</a>'  # noqa: E731
    lines = [f"<b>네이버페이 적립 — {d['date']}</b>" + ("" if mode == "full" else " (추가)")]
    for name, items in _sections(d, mode):
        lines.append(f"\n<b>{name}</b>")
        lines += _item_lines(items, fmt) or ["없음"]
    if page_url:
        lines.append(f'\n<a href="{html.escape(page_url)}">전체 목록 보기</a>')
    for text in _chunks(lines, 4000):                         # 메시지 최대 4096자
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=20, data={
            "chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"})
        r.raise_for_status()
    print(f"텔레그램 전송 완료 ({mode})", file=sys.stderr)
    return True


# ───────────────────────── main ─────────────────────────
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="네이버페이 적립 링크 일일 정리")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--state", default="data/state.json")
    ap.add_argument("--out", default="site")
    ap.add_argument("--from-file", nargs="*", help="저장해 둔 글 HTML 로 오프라인 실행(테스트용)")
    ap.add_argument("--no-notify", "--no-telegram", dest="no_notify", action="store_true",
                    help="텔레그램·디스코드 알림 끄기")
    ap.add_argument("--force-notify", action="store_true",
                    help="오늘 이미 보냈어도 전체 요약을 다시 보냄 (수동 재전송용)")
    args = ap.parse_args(argv)

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    today = today_kst()
    t = today.isoformat()

    if args.from_file:
        found = []
        for f in args.from_file:
            soup = BeautifulSoup(Path(f).read_text(encoding="utf-8"), "html.parser")
            content = find_content(soup, cfg["sources"][0].get("content_selectors", []))
            title = soup.title.get_text() if soup.title else Path(f).name
            found += extract_links(content_to_lines(content), f"file:{Path(f).name}",
                                   cfg["allow_domains"], t, parse_title_date(title))
        errors: list[str] = []
    else:
        found, errors = collect(cfg, t, Fetcher(cfg.get("request_delay", 1.5)))

    state_path = Path(args.state)
    state, meta_ = load_state(state_path)
    new = merge(state, found, t)
    prune(state, today, cfg.get("keep_days", 30))

    d = build_digest(state, cfg, today)
    out = Path(args.out)
    (out / "daily").mkdir(parents=True, exist_ok=True)
    html_doc = render_html(d)
    (out / "index.html").write_text(html_doc, encoding="utf-8")
    (out / "daily" / f"{t}.html").write_text(html_doc, encoding="utf-8")
    (out / "daily" / f"{t}.md").write_text(render_markdown(d), encoding="utf-8")

    print(f"수집 {len(found)}개 / 신규 {len(new)}개 / 새 클릭적립 {len(d['new_clicks'])}개", file=sys.stderr)
    for e in errors:
        print("⚠️ " + e, file=sys.stderr)

    mode = None if args.no_notify else ("full" if args.force_notify else notify_mode(d, meta_, cfg))
    notify_failed = False
    if mode:
        ok = False
        for name, fn in (("텔레그램", send_telegram), ("디스코드", send_discord)):
            try:
                ok = fn(d, cfg.get("page_url") or None, mode) or ok
            except Exception as e:  # noqa: BLE001
                notify_failed = True
                print(f"⚠️ {name} 실패: {e}", file=sys.stderr)
        if not ok:
            notify_failed = True
            print("⚠️ 알림이 하나도 전송되지 않음 — 오늘 요약은 다음 실행에서 다시 시도", file=sys.stderr)
        elif mode == "full":
            meta_["last_summary"] = t   # 실제로 보낸 경우에만 '오늘 요약 보냄' 표시
    elif not args.no_notify:
        print("알림: 오늘 요약은 이미 보냈고 새 클릭적립 없음 → 전송 생략", file=sys.stderr)
    save_state(state_path, state, meta_)

    # 수집이 전부 실패했거나 알림을 못 보냈으면 실패 코드 → Actions 에 빨간불 + GitHub 메일
    return 1 if (errors and not found) or notify_failed else 0


if __name__ == "__main__":
    sys.exit(main())
