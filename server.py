"""
틈이(Teumi) MCP 서버
- 도구 1개: find_spaces
- 하는 일: 기준 장소 좌표 찾기 → 주변 후보 검색 → 후보별 블로그 후기를 '동시에' 검색
           → 최근 2년·협찬 필터 → 도보/머물 시간 계산 → 에이전트가 고를 수 있게 정리해서 반환
- 판단(분위기에 맞는 3곳 고르기, 근거 요약, 신뢰도 표시)은 에이전트(LLM)가 한다.
"""

from __future__ import annotations

import asyncio
import html
import math
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

KST = timezone(timedelta(hours=9))
KAKAO_LOCAL_URL = "https://dapi.kakao.com/v2/local/search/keyword.json"
KAKAO_BLOG_URL = "https://dapi.kakao.com/v2/search/blog"

WALK_M_PER_MIN = 67          # 성인 평균 보행 속도 약 4km/h
REVIEW_YEARS = 2             # 최근 2년 이내 글만 근거로 인정
AD_WORDS = ("협찬", "체험단", "제공받아", "제공 받아", "원고료", "소정의", "지원받아", "지원 받아")
TEA_WORDS = ("차", "티", "녹차", "홍차", "말차", "전통차")
TYPE_TO_QUERY = {"카페": "카페", "서점": "서점", "갤러리": "갤러리", "공원": "공원", "식사": "맛집"}

# 테스트에서 가짜 응답을 끼워 넣을 때만 쓰는 자리 (운영에서는 None)
_TEST_TRANSPORT: httpx.AsyncBaseTransport | None = None

mcp = FastMCP(
    name="teumi",
    instructions="틈이: 약속 사이 남는 시간에 기준 장소 근처 공간을 찾아 주는 도구 서버",
    host="0.0.0.0",
    port=int(os.environ.get("MCP_PORT", "8000")),
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


# ---------------------------------------------------------------- 작은 도우미들
def _clean(text: str) -> str:
    """카카오 응답의 <b> 태그와 &quot; 같은 기호를 지워 평문으로."""
    text = re.sub(r"<[^>]+>", "", text or "")
    return html.unescape(text).strip()


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "").lower()


def _radius_for(minutes: int | None) -> int:
    if minutes is None:
        return 700
    if minutes <= 30:
        return 400
    if minutes <= 60:
        return 700
    return 1200


def _query_for(space_type: str, purposes: list[str]) -> str:
    if space_type == "카페" and any(p.strip() in TEA_WORDS for p in purposes):
        return "찻집"
    return TYPE_TO_QUERY.get(space_type, "카페")


def _dong_of(address: str) -> str:
    """'서울 종로구 소격동 165' → '소격동' (못 찾으면 구 이름, 그것도 없으면 빈 값)"""
    tokens = (address or "").split()
    for t in tokens:
        if re.search(r"(동|가|읍|면|리)$", t) and not t.endswith("시"):
            return t
    for t in tokens:
        if t.endswith("구"):
            return t
    return ""


def _mentions_place(name: str, text: str) -> bool:
    """후기 본문/제목이 그 장소를 언급하는지 (지점명 띄어쓰기 차이 허용)."""
    n, t = _norm(name), _norm(text)
    if n and n in t:
        return True
    # '카페 어니언 안국점' → 지점명(…점)과 일반 단어(카페 등)를 빼고 핵심 이름 '어니언'으로 확인
    generic = {"카페", "서점", "갤러리", "공원", "식당", "책방", "cafe", "coffee"}
    core = [w for w in name.split() if w.lower() not in generic and not w.endswith("점")]
    return bool(core) and len(core[0]) >= 2 and _norm(core[0]) in t


def _parse_dt(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None


# ---------------------------------------------------------------- 카카오 호출
async def _get(client: httpx.AsyncClient, url: str, params: dict[str, Any]) -> dict | None:
    """실패하면 한 번만 다시 시도. 그래도 실패면 None."""
    for attempt in range(2):
        try:
            r = await client.get(url, params=params)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        if attempt == 0:
            await asyncio.sleep(0.3)
    return None


async def _find_anchor(client: httpx.AsyncClient, anchor: str) -> dict | None:
    for q in (anchor, anchor.replace(" ", "")):
        data = await _get(client, KAKAO_LOCAL_URL, {"query": q, "size": 1})
        if data and data.get("documents"):
            return data["documents"][0]
    return None


async def _blog_for(client: httpx.AsyncClient, place: dict, cutoff: datetime) -> dict:
    name = place["place_name"]
    dong = _dong_of(place.get("address_name", ""))
    query = f"{name} {dong}".strip()
    data = await _get(client, KAKAO_BLOG_URL, {"query": query, "size": 15, "sort": "accuracy"})
    if data is None:
        return {"search_ok": False, "query": query, "reviews": [], "excluded": {}}

    kept, excluded = [], {"older_than_2y": 0, "ad": 0, "not_about_place": 0}
    for d in data.get("documents", []):
        title, body = _clean(d.get("title", "")), _clean(d.get("contents", ""))
        dt = _parse_dt(d.get("datetime", ""))
        if dt is None or dt < cutoff:
            excluded["older_than_2y"] += 1
            continue
        if any(w in title or w in body for w in AD_WORDS):
            excluded["ad"] += 1
            continue
        if not _mentions_place(name, title + " " + body):
            excluded["not_about_place"] += 1
            continue
        kept.append({
            "title": title,
            "date": dt.astimezone(KST).strftime("%Y-%m-%d"),
            "url": d.get("url", ""),
            "snippet": body[:160],
        })
    return {"search_ok": True, "query": query, "reviews": kept[:4],
            "valid_review_count": len(kept), "excluded": excluded}


# ---------------------------------------------------------------- 도구 본체
async def run_find_spaces(anchor: str, space_type: str, minutes: int | None,
                          moods: list[str], purposes: list[str], sort: str) -> dict:
    key = os.environ.get("KAKAO_REST_KEY", "").strip()
    if not key and _TEST_TRANSPORT is None:
        return {"status": "ERROR", "message": "서버에 KAKAO_REST_KEY 시크릿이 설정되지 않았습니다."}

    now = datetime.now(KST)
    cutoff = now - timedelta(days=365 * REVIEW_YEARS)
    radius = _radius_for(minutes)
    query = _query_for(space_type, purposes or [])
    max_candidates = 5 if sort == "거리" else 10

    async with httpx.AsyncClient(
        headers={"Authorization": f"KakaoAK {key}"},
        timeout=httpx.Timeout(6.0),
        transport=_TEST_TRANSPORT,
    ) as client:
        base = await _find_anchor(client, anchor)
        if base is None:
            return {"status": "ANCHOR_NOT_FOUND",
                    "message": f"'{anchor}'의 위치를 찾지 못했습니다. 장소 이름을 다시 확인해 달라고 안내하세요."}

        radius_used = radius
        nearby = await _get(client, KAKAO_LOCAL_URL, {
            "query": query, "x": base["x"], "y": base["y"],
            "radius": radius, "sort": "distance", "size": 15})
        docs = (nearby or {}).get("documents", [])
        if not docs:  # 반경 안에 없으면 한 번만 넓혀 본다
            radius_used = min(radius * 2, 2000)
            nearby = await _get(client, KAKAO_LOCAL_URL, {
                "query": query, "x": base["x"], "y": base["y"],
                "radius": radius_used, "sort": "distance", "size": 15})
            docs = (nearby or {}).get("documents", [])
        if not docs:
            return {"status": "NO_PLACES",
                    "anchor": {"name": base["place_name"], "address": base.get("address_name", "")},
                    "message": f"반경 {radius_used}m 안에서 '{query}'를 찾지 못했습니다."}

        # 기준 장소 자기 자신은 후보에서 뺀다
        docs = [d for d in docs if d.get("id") != base.get("id")][:max_candidates]

        # 핵심: 후보별 블로그 검색을 '동시에' 실행
        blogs = await asyncio.gather(*(_blog_for(client, d, cutoff) for d in docs))

    candidates = []
    for d, b in zip(docs, blogs):
        dist = int(d.get("distance") or 0)
        walk = math.ceil(dist / WALK_M_PER_MIN) if dist else 1
        stay = (minutes - walk * 2) if minutes is not None else None
        candidates.append({
            "name": d["place_name"],
            "category": (d.get("category_name") or "").split(" > ")[-1],
            "category_full": d.get("category_name", ""),
            "distance_m": dist,
            "walk_min": walk,
            "stay_min": stay,
            "enough_time": (stay is None) or (stay >= 15),
            "address": d.get("road_address_name") or d.get("address_name", ""),
            "place_url": d.get("place_url", ""),
            **b,
        })

    nearest = min(candidates, key=lambda c: c["distance_m"])
    return {
        "status": "OK",
        "today": now.strftime("%Y-%m-%d"),
        "review_cutoff": cutoff.strftime("%Y-%m-%d"),
        "anchor": {"name": base["place_name"], "address": base.get("address_name", "")},
        "search": {"query": query, "radius_m": radius_used, "sort": sort,
                   "remaining_min": minutes, "moods": moods, "purposes": purposes},
        "nearest": {"name": nearest["name"], "walk_min": nearest["walk_min"]},
        "candidates": candidates,
    }


@mcp.tool()
async def find_spaces(
    anchor: str,
    space_type: str = "카페",
    minutes: int | None = None,
    moods: list[str] | None = None,
    purposes: list[str] | None = None,
    sort: str = "취향",
) -> dict:
    """기준 장소 근처에서 남는 시간 동안 머물 공간 후보와, 후보별 최근 2년 이내 블로그 후기 근거를 한 번에 찾아 줍니다.

    사용자가 장소 추천을 원하면 이 도구를 정확히 한 번 호출하세요. 후보마다 후기 검색이 이미 끝난 상태로 돌아옵니다.
    - anchor: 기준 장소 정식 명칭 (예: 국립현대미술관 서울관)
    - space_type: 카페, 서점, 갤러리, 공원, 식사, 기타 중 하나
    - minutes: 남는 시간(분). 모르면 비워 둠
    - moods: 원하는 분위기 단어 목록 (예: ["조용한", "창가"])
    - purposes: 원하는 메뉴나 목적 (예: ["말차"], ["책 읽기"])
    - sort: "취향"(기본) 또는 "거리"
    반환값의 candidates에는 거리, 도보 시간(walk_min), 머물 수 있는 시간(stay_min), 카카오맵 링크,
    그리고 2년 지난 글·협찬 글·다른 장소 글을 이미 걸러낸 reviews가 들어 있습니다.
    reviews에 없는 내용은 절대 지어내지 마세요.
    """
    return await run_find_spaces(anchor, space_type, minutes, moods or [], purposes or [], sort)


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
