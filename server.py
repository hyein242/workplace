"""
틈플(Teumple) MCP 서버 — 틈새 시간 + Place
- 도구 1개: find_spaces
- 하는 일: 기준 장소 좌표 찾기 → 주변 후보 검색 → 후보별 블로그 후기를 '동시에' 검색
           → 최근 2년·협찬 필터 → 도보/머물 시간 계산 → 에이전트가 고를 수 있게 정리해서 반환
- 판단(분위기에 맞는 3곳 고르기, 근거 요약, 신뢰도 표시)은 에이전트(LLM)가 한다.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
import math
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("teumple")

KST = timezone(timedelta(hours=9))
KAKAO_LOCAL_URL = "https://dapi.kakao.com/v2/local/search/keyword.json"
KAKAO_BLOG_URL = "https://dapi.kakao.com/v2/search/blog"

WALK_M_PER_MIN = 67          # 성인 평균 보행 속도 약 4km/h
REVIEW_YEARS = 2             # 최근 2년 이내 글만 근거로 인정
AD_WORDS = ("협찬", "체험단", "제공받아", "제공 받아", "원고료", "소정의", "지원받아", "지원 받아")
TEA_WORDS = ("차", "티", "녹차", "홍차", "말차", "전통차")
TYPE_TO_QUERY = {"카페": "카페", "서점": "서점", "갤러리": "갤러리", "공원": "공원", "식사": "맛집",
                 "도서관": "도서관", "미술관": "미술관", "박물관": "박물관"}
# 돈 없이 머물 수 있는 공간: 종류를 정하지 않았으면 이 네 가지를 한꺼번에 찾는다
FREE_QUERIES = ["도서관", "공원", "미술관", "박물관"]
FREE_FRIENDLY = {"공원", "도서관", "갤러리", "미술관", "박물관", "서점"}

# 테스트에서 가짜 응답을 끼워 넣을 때만 쓰는 자리 (운영에서는 None)
_TEST_TRANSPORT: httpx.AsyncBaseTransport | None = None

mcp = FastMCP(
    name="teumple",
    instructions="틈플(틈새 시간 + Place): 약속 사이 붕 뜬 시간에, 돈을 쓰지 않아도 되는 곳까지 포함해 기준 장소 근처 머물 곳을 찾아 주는 도구 서버",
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
class KakaoAuthError(Exception):
    """키가 틀렸거나 권한이 없을 때 (401/403). 다시 시도해도 소용없으니 바로 알린다."""


async def _get(client: httpx.AsyncClient, url: str, params: dict[str, Any]) -> dict | None:
    """실패하면 한 번만 다시 시도. 그래도 실패면 None."""
    for attempt in range(2):
        try:
            r = await client.get(url, params=params)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (401, 403):
                raise KakaoAuthError(f"카카오 API 인증 실패({r.status_code})")
            log.warning("kakao %s -> HTTP %s", url.rsplit("/", 1)[-1], r.status_code)
        except KakaoAuthError:
            raise
        except Exception as e:
            log.warning("kakao %s -> %s", url.rsplit("/", 1)[-1], type(e).__name__)
        if attempt == 0:
            await asyncio.sleep(0.3)
    return None


async def _find_anchor(client: httpx.AsyncClient, anchor: str) -> dict | None:
    for q in (anchor, anchor.replace(" ", "")):
        data = await _get(client, KAKAO_LOCAL_URL, {"query": q, "size": 1})
        if data and data.get("documents"):
            return data["documents"][0]
    return None


def _cost_flags(texts: list[str]) -> dict:
    joined = " ".join(texts)
    free = bool(re.search(r"무료\s*(입장|관람|전시|이용)|입장료\s*(는|가)?\s*(없|무료)|무료로\s*(관람|입장|이용)", joined))
    paid = bool(re.search(r"입장료|관람료|유료", joined)) and not free
    return {"free": free, "paid": paid}


def _cost_hint(category_full: str, flags: dict) -> str:
    """비용 단서. 카카오는 가격 정보를 주지 않으므로 '카테고리'와 '후기 언급'으로만 판단하고, 근거 수준을 그대로 밝힌다."""
    if any(k in category_full for k in ("도서관", "공원", "산책로", "광장", "쉼터")):
        return "대체로 무료(공공 공간)"
    if flags.get("free"):
        return "후기에 무료 언급"
    if flags.get("paid"):
        return "후기에 입장료·유료 언급"
    if any(k in category_full for k in ("서점", "책방")):
        return "구경은 무료(구매 시 비용)"
    if any(k in category_full for k in ("카페", "음식점", "술집")):
        return "이용 시 비용(음료·식사)"
    return "비용 확인 필요"


async def _blog_for(client: httpx.AsyncClient, place: dict, cutoff: datetime) -> dict:
    name = place["place_name"]
    dong = _dong_of(place.get("address_name", ""))
    query = f"{name} {dong}".strip()
    data = await _get(client, KAKAO_BLOG_URL, {"query": query, "size": 15, "sort": "accuracy"})
    if data is None:
        return {"search_ok": False, "query": query, "reviews": [], "valid_review_count": 0,
                "excluded": {}, "_cost": {"free": False, "paid": False}}

    kept, excluded = [], {"older_than_2y": 0, "ad": 0}
    for d in data.get("documents", []):
        title, body = _clean(d.get("title", "")), _clean(d.get("contents", ""))
        dt = _parse_dt(d.get("datetime", ""))
        if dt is None or dt < cutoff:
            excluded["older_than_2y"] += 1
            continue
        if any(w in title or w in body for w in AD_WORDS):
            excluded["ad"] += 1
            continue
        # 영문 상호(예: CAFE ONION ↔ 후기 속 '어니언')는 이름이 안 겹칠 수 있어 버리지 않고 표시만 한다
        kept.append({
            "title": title,
            "date": dt.astimezone(KST).strftime("%Y-%m-%d"),
            "url": d.get("url", ""),
            "snippet": body[:160],
            "mentions_place": _mentions_place(name, title + " " + body),
        })
    kept.sort(key=lambda k: not k["mentions_place"])  # 장소명이 나온 글을 앞으로
    cost = _cost_flags([k["title"] + " " + k["snippet"] for k in kept])
    return {"search_ok": True, "query": query, "reviews": kept[:4],
            "valid_review_count": len(kept),
            "named_review_count": sum(k["mentions_place"] for k in kept),
            "excluded": excluded, "_cost": cost}


def _plan_queries(space_type: str, purposes: list[str], free_only: bool) -> tuple[list[str], str | None]:
    if not free_only:
        return [_query_for(space_type, purposes)], None
    if space_type in FREE_FRIENDLY:
        return [TYPE_TO_QUERY[space_type]], None
    note = None
    if space_type in ("카페", "식사"):
        note = f"{space_type}은(는) 보통 비용이 들어서, 돈 없이 머물 수 있는 공간(도서관·공원·미술관·박물관)으로 대신 찾았습니다."
    return list(FREE_QUERIES), note


async def _nearby(client: httpx.AsyncClient, queries: list[str], base: dict, radius: int) -> list[dict]:
    results = await asyncio.gather(*(_get(client, KAKAO_LOCAL_URL, {
        "query": q, "x": base["x"], "y": base["y"],
        "radius": radius, "sort": "distance", "size": 15}) for q in queries))
    merged: dict[str, dict] = {}
    for r in results:
        for d in (r or {}).get("documents", []):
            merged.setdefault(d.get("id") or d.get("place_name"), d)
    return sorted(merged.values(), key=lambda d: int(d.get("distance") or 0))


# ---------------------------------------------------------------- 입력값 정리
ALLOWED_TYPES = set(TYPE_TO_QUERY) | {"기타"}


def _sanitize(anchor: str, space_type: str, minutes: Any, moods: list, purposes: list, sort: str):
    """도구 입력을 안전한 범위로 맞춘다. 검색어로만 쓰이며 호출 주소(도메인)는 바뀌지 않는다."""
    anchor = re.sub(r"\s+", " ", str(anchor or "")).strip()[:50]
    space_type = space_type if space_type in ALLOWED_TYPES else "기타"
    try:
        minutes = None if minutes in (None, "") else max(0, min(int(minutes), 600))
    except (TypeError, ValueError):
        minutes = None
    moods = [str(m)[:20] for m in (moods or [])][:5]
    purposes = [str(p)[:20] for p in (purposes or [])][:5]
    sort = "거리" if sort == "거리" else "취향"
    return anchor, space_type, minutes, moods, purposes, sort


# ---------------------------------------------------------------- 도구 본체
async def run_find_spaces(anchor: str, space_type: str, minutes: int | None,
                          moods: list[str], purposes: list[str], sort: str,
                          free_only: bool = False) -> dict:
    anchor, space_type, minutes, moods, purposes, sort = _sanitize(
        anchor, space_type, minutes, moods, purposes, sort)
    key = os.environ.get("KAKAO_REST_KEY", "").strip()
    if not key and _TEST_TRANSPORT is None:
        return {"status": "ERROR", "message": "서버에 KAKAO_REST_KEY 시크릿이 설정되지 않았습니다."}
    if not (anchor or "").strip():
        return {"status": "NEED_ANCHOR", "message": "기준 장소가 없습니다. 어느 장소 근처에서 찾을지 사용자에게 물어보세요."}

    now = datetime.now(KST)
    cutoff = now - timedelta(days=365 * REVIEW_YEARS)
    radius = _radius_for(minutes)
    queries, note = _plan_queries(space_type, purposes or [], free_only)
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
        docs = await _nearby(client, queries, base, radius)
        if not docs:  # 반경 안에 없으면 한 번만 넓혀 본다
            radius_used = min(radius * 2, 2000)
            docs = await _nearby(client, queries, base, radius_used)
        # 기준 장소 자기 자신은 후보에서 뺀다
        docs = [d for d in docs if d.get("id") != base.get("id")][:max_candidates]
        if not docs:
            return {"status": "NO_PLACES",
                    "anchor": {"name": base["place_name"], "address": base.get("address_name", "")},
                    "message": f"반경 {radius_used}m 안에서 {', '.join(queries)}을(를) 찾지 못했습니다."}

        # 핵심: 후보별 블로그 검색을 '동시에' 실행
        blogs = await asyncio.gather(*(_blog_for(client, d, cutoff) for d in docs))

    candidates = []
    for d, b in zip(docs, blogs):
        dist = int(d.get("distance") or 0)
        walk = math.ceil(dist / WALK_M_PER_MIN) if dist else 1
        stay = (minutes - walk * 2) if minutes is not None else None
        cost = b.pop("_cost")
        candidates.append({
            "name": d["place_name"],
            "category": (d.get("category_name") or "").split(" > ")[-1],
            "category_full": d.get("category_name", ""),
            "distance_m": dist,
            "walk_min": walk,
            "stay_min": stay,
            "enough_time": (stay is None) or (stay >= 15),
            "cost_hint": _cost_hint(d.get("category_name", ""), cost),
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
        "search": {"queries": queries, "radius_m": radius_used, "sort": sort, "free_only": free_only,
                   "remaining_min": minutes, "moods": moods, "purposes": purposes},
        "note": note,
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
    free_only: bool = False,
) -> dict:
    """기준 장소 근처에서 남는 시간 동안 머물 공간 후보와, 후보별 최근 2년 이내 블로그 후기 근거를 한 번에 찾아 줍니다.

    사용자가 장소 추천을 원하면 이 도구를 정확히 한 번 호출하세요. 후보마다 후기 검색이 이미 끝난 상태로 돌아옵니다.
    기준 장소를 모르면 이 도구를 부르지 말고 사용자에게 어디 근처인지 먼저 물어보세요.
    - anchor: 기준 장소 정식 명칭 (예: 국립현대미술관 서울관)
    - space_type: 카페, 서점, 갤러리, 공원, 도서관, 미술관, 박물관, 식사, 기타 중 하나
    - minutes: 남는 시간(분). 모르면 비워 둠
    - moods: 원하는 분위기 단어 목록 (예: ["조용한", "창가"])
    - purposes: 원하는 메뉴나 목적 (예: ["말차"], ["책 읽기"])
    - sort: "취향"(기본) 또는 "거리"
    - free_only: 사용자가 돈 없이, 무료로, 돈 안 쓰고, 비용 부담 없이 머물 곳을 원하면 true.
      종류를 정하지 않았으면 도서관·공원·미술관·박물관을 함께 찾습니다.
    반환값의 candidates에는 거리, 도보 시간(walk_min), 머물 수 있는 시간(stay_min), 비용 단서(cost_hint),
    카카오맵 링크, 그리고 2년 지난 글·협찬 글·다른 장소 글을 이미 걸러낸 reviews가 들어 있습니다.
    reviews의 mentions_place가 false인 글은 장소명이 본문에 안 보이는 글이니 약한 근거로만 쓰세요.
    cost_hint는 확정 가격이 아니라 단서이니 그 수준 그대로 전달하세요. reviews에 없는 내용은 절대 지어내지 마세요.
    status가 OK가 아니면 message 안내를 따르세요.
    """
    started = time.perf_counter()
    try:
        result = await run_find_spaces(anchor, space_type, minutes, moods or [], purposes or [], sort, bool(free_only))
    except KakaoAuthError as e:
        result = {"status": "API_ERROR", "message": f"{e}. 지금은 장소 검색을 할 수 없다고 사용자에게 안내하세요."}
    except Exception as e:  # 예상 못 한 오류도 에이전트가 멈추지 않게 상태로 돌려준다
        log.exception("find_spaces failed")
        result = {"status": "ERROR", "message": f"일시적인 오류로 검색하지 못했습니다({type(e).__name__}). 잠시 후 다시 시도해 달라고 안내하세요."}
    log.info("find_spaces status=%s candidates=%s free_only=%s %.2fs", result.get("status"),
             len(result.get("candidates", [])), bool(free_only), time.perf_counter() - started)
    return result


@mcp.custom_route("/health", methods=["GET"])
async def health(_request):
    from starlette.responses import JSONResponse
    return JSONResponse({"status": "ok"})


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
