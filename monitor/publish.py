"""GitHub Actions용 한 번 실행: 모든 소스를 읽어 deals.json을 만든다.

이전 deals.json(Pages에 올라가 있는 것)을 받아 이어 붙이므로 따로 DB가 없다.
최근 글은 고르지 않은 것도 모두 싣는다. 태블릿 앱이 사용자 키워드로 다시 고르기 때문이다.

실행: python -m monitor.publish --out site/deals.json --prev-url https://.../deals.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from monitor.config import Settings, load_settings
from monitor.fetcher import Fetcher
from monitor.models import Post, Source
from monitor.rules import LATE_MULTIPLIER, is_noise, judge, judge_ssalmuk, judge_youtube
from monitor.sources import parse

log = logging.getLogger("monitor.publish")

KEEP_HOURS = 24         # 고르지 않은 글 보관 시간
KEEP_PICKED_HOURS = 48  # 고른 글 보관 시간
REQUIRED = ("id", "source", "title", "url", "posted_at")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def build_items(posts_by_source: dict[Source, list[Post]], s: Settings, now: datetime) -> list[dict]:
    instant = [(w, None) for w in s.default_instant]
    exclude = [(w, None) for w in s.default_exclude]
    items = []
    for source, posts in posts_by_source.items():
        for p in posts:
            if source.kind == "youtube":
                v = judge_youtube(p, s, exclude)
            elif source.kind == "ssalmuk":
                v = judge_ssalmuk(p, exclude, now)
            else:
                v = judge(p, source, s, instant, exclude, now)
            items.append({
                "id": f"{p.source}:{p.post_id}",
                "source": p.source,
                "source_label": source.label or source.name,
                "category": v.category,
                "title": p.title,
                "url": p.url,
                "posted_at": _iso(p.posted_at),
                "recommends": p.recommends,
                "comments": p.comments,
                "ended": p.ended,
                "pick": v.action if v.action in ("instant", "queue") else None,
                "fire": v.fire,
                "label": v.label,
                "picked_at": None,  # merge가 처음 골라진 시각을 채운다
                # 끝날 때까지 나이와 상관없이 보관 (쌀먹 라이프의 진행 중 쌀먹 이벤트)
                "sticky": source.kind == "ssalmuk" and v.action in ("instant", "queue"),
            })
    return items


def merge(prev: list, current: list[dict], now: datetime,
          failed: set[str] = frozenset()) -> list[dict]:
    """failed: 이번에 수집에 실패한 소스 이름. 그 소스의 sticky 글은 다음 성공까지 그대로 둔다."""
    current_ids = {i["id"] for i in current}
    by_id: dict[str, dict] = {}
    for item in prev:
        if isinstance(item, dict) and all(k in item for k in REQUIRED):
            by_id[item["id"]] = item
    for item in current:
        old = by_id.get(item["id"])
        if old and old.get("pick") and not item["pick"]:
            # 한 번 고른 글은 나이 제한(6시간)이 지나도 계속 보인다
            item = {**item, "pick": old["pick"], "fire": item["fire"] or old.get("fire", False),
                    "label": item["label"] or old.get("label", "")}
        if item["pick"]:
            # 처음 골라진 시각. 앱은 이 순서로 보여줘서 늦게 골라진 글도 맨 위에 온다
            item = {**item, "picked_at": (old or {}).get("picked_at") or _iso(now)}
        by_id[item["id"]] = item

    kept = []
    for item in by_id.values():
        try:
            age = now - _parse_iso(item["posted_at"])
        except ValueError:
            continue
        if item.get("sticky") and (item["id"] in current_ids or item["source"] in failed):
            kept.append(item)  # 사이트에 아직 진행 중으로 올라와 있다
            continue
        limit = KEEP_PICKED_HOURS if item.get("pick") else KEEP_HOURS
        if age <= timedelta(hours=limit):
            kept.append(item)
    kept.sort(key=lambda i: i["posted_at"], reverse=True)
    return kept


def apply_noise(items: list[dict], s: Settings) -> list[dict]:
    """폐지줍기 표시를 모든 글에 다시 매긴다. 이전 실행에서 넘어온 글도 지금 기준을 따른다."""
    for item in items:
        item["noise"] = (not item.get("fire")
                         and not item["source"].startswith(("youtube:", "ssalmuk:"))
                         and is_noise(item["title"], s))
    return items


def rules_of(s: Settings, skip: set[str]) -> dict:
    """앱의 '수집 기준' 화면에 보일 실제 기준 값. settings.yaml에서 그대로 옮긴다."""
    return {
        "instant_keywords": s.default_instant,
        "exclude_keywords": s.default_exclude,
        "giftcard_keywords": s.keywords.get("상품권", []),
        "giftcard_min_discount": s.giftcard_min_discount,
        "discontinue_keywords": s.discontinue_keywords,
        "card_keywords": s.card_keywords,
        "noise_keywords": list(s.noise_keywords),
        "noise_max_won": s.noise_max_won,
        "reaction": {k: {"window_min": r.window_min, "recommends": r.recommends, "comments": r.comments}
                     for k, r in s.reaction.items()},
        "late_multiplier": LATE_MULTIPLIER,
        "watch_hours": s.watch_hours,
        "keep_hours": KEEP_HOURS,
        "keep_picked_hours": KEEP_PICKED_HOURS,
        "sources": [{"label": x.label, "categories": list(x.categories)} for x in active_sources(s, skip)],
    }


def render(items: list[dict], sources: list[dict], now: datetime, rules: dict | None = None) -> dict:
    return {"version": 1, "generated_at": _iso(now), "sources": sources, "items": items,
            "rules": rules or {}}


def active_sources(s: Settings, skip: set[str]) -> list[Source]:
    """켜진 소스 중 skip에 없는 것. GitHub 서버를 막는 소스(FM코리아 430)는 --skip으로 뺀다."""
    return [x for x in s.sources if x.enabled and x.name not in skip]


async def collect(s: Settings, client: httpx.AsyncClient,
                  skip: set[str] = frozenset()) -> tuple[dict[Source, list[Post]], list[dict]]:
    fetcher = Fetcher(client, s.user_agent, s.host_gap_sec)
    posts_by_source, statuses = {}, []
    for src in active_sources(s, set(skip)):
        try:
            posts = parse(src, await fetcher.get(src.url), datetime.now(timezone.utc))
            posts_by_source[src] = posts
            statuses.append({"name": src.name, "label": src.label, "ok": True, "error": None,
                             "count": len(posts)})
        except Exception as e:  # 한 소스 실패가 나머지를 막지 않는다
            log.warning("%s 실패: %s", src.name, e)
            statuses.append({"name": src.name, "label": src.label, "ok": False,
                             "error": str(e)[:120], "count": 0})
    return posts_by_source, statuses


async def load_prev(client: httpx.AsyncClient, url: str | None) -> list:
    if not url:
        return []
    try:
        r = await client.get(url, timeout=20)
        if r.status_code != 200:
            log.warning("이전 deals.json 없음 (HTTP %d) — 새로 시작", r.status_code)
            return []
        return r.json().get("items", [])
    except (httpx.HTTPError, ValueError, AttributeError) as e:
        log.warning("이전 deals.json을 읽지 못함: %s — 새로 시작", e)
        return []


async def run(out: Path, prev_url: str | None, skip: set[str] = frozenset()) -> dict:
    s = load_settings()
    async with httpx.AsyncClient() as client:
        prev = await load_prev(client, prev_url)
        posts_by_source, statuses = await collect(s, client, skip)
    now = datetime.now(timezone.utc)
    failed = {x["name"] for x in statuses if not x["ok"]}
    items = apply_noise(merge(prev, build_items(posts_by_source, s, now), now, failed), s)
    doc = render(items, statuses, now, rules_of(s, set(skip)))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return doc


def main() -> None:
    ap = argparse.ArgumentParser(description="deals.json 만들기")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--prev-url", default=None)
    ap.add_argument("--skip", action="append", default=[], help="건너뛸 소스 이름 (여러 번 가능)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    doc = asyncio.run(run(args.out, args.prev_url, set(args.skip)))
    ok = sum(1 for x in doc["sources"] if x["ok"])
    picked = sum(1 for x in doc["items"] if x["pick"])
    print(f"소스 {ok}/{len(doc['sources'])} 성공, 글 {len(doc['items'])}건 (고른 글 {picked}건)")
    if ok == 0:
        raise SystemExit("모든 소스가 실패했습니다")


if __name__ == "__main__":
    main()
