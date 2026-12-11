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
from urllib.parse import quote
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from mcp.server.transport_security import TransportSecuritySettings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("teumple")

KST = timezone(timedelta(hours=9))
KAKAO_LOCAL_URL = "https://dapi.kakao.com/v2/local/search/keyword.json"
KAKAO_BLOG_URL = "https://dapi.kakao.com/v2/search/blog"

WALK_M_PER_MIN = 67          # 성인 평균 보행 속도 약 4km/h
DETOUR_FACTOR = 1.3          # 카카오 거리는 직선거리 → 실제 걷는 길은 대략 1.2~1.3배 (Levinson & El-Geneidy 2009 참고, 보정값)
MIN_CANDIDATES = 3           # 쓸 만한 후보가 이보다 적으면 반경을 한 번 넓힌다
MAX_RADIUS = 2000
# 사람이 머물 수 없는 무인 시설: 서버에서 미리 뺀다
UNSTAFFED_WORDS = ("스마트도서관", "무인", "대출기", "반납", "도서자판기", "예약도서")
OUTDOOR_WORDS = ("공원", "마당", "광장", "숲", "산책로", "정원", "놀이터")
CLOSED_MONDAY_TYPES = ("미술관", "박물관", "갤러리", "전시")
PUBLIC_TYPES = ("도서관", "공원", "미술관", "박물관", "기념관", "전시", "광장")
# 늦은 시간(21시~9시)에 문을 닫았을 가능성이 큰 실내 공공시설. 영업시간 데이터가 없어 시간대로만 판단하므로
# 빼지 않고 같은 조건에서 뒤로 미루고 hours_check로 표시한다 (22시까지 여는 도서관도 있기 때문)
LATE_CLOSED_TYPES = ("도서관", "미술관", "박물관", "기념관", "갤러리", "전시", "서점")
LATE_START, LATE_END = 21, 9
RETURN_BUFFER_MIN = 5          # 돌아갈 시각 계산 시 길 헤맴·신호 대기 여유
_NOW_OVERRIDE: "datetime | None" = None   # 테스트용 현재 시각 고정
# 검색어별로 '진짜 그 종류'인지 카카오 카테고리로 확인한다 (키워드 검색에 주차장·다른 가게가 섞여 나오기 때문)
CATEGORY_OK = {
    "카페": ("카페",), "찻집": ("카페", "찻집", "전통차"), "서점": ("서점", "책방"),
    "갤러리": ("갤러리", "미술관", "전시"), "미술관": ("미술관", "갤러리", "전시"),
    "박물관": ("박물관", "기념관", "전시"), "도서관": ("도서관",),
    "공원": ("공원", "광장", "산책로", "정원", "숲"), "맛집": ("음식점",),
    "스터디카페": ("스터디", "독서실"), "보드게임카페": ("보드",), "PC방": ("PC방", "피시방"), "만화카페": ("만화",),
}
# 새로 추가한 종류는 카카오 카테고리 표기가 일정하지 않아 이름도 함께 본다
NAME_CHECK_QUERIES = {"스터디카페", "보드게임카페", "PC방", "만화카페"}
# 일반 카페 요청에서는 빼는 '테마형' 카페 (키즈카페는 아이 동반 요청이면 허용)
THEME_CAFE_WORDS = ("스터디", "독서실", "만화", "보드", "PC방", "피시방")
TIME_FEE_WORDS = ("스터디", "독서실", "만화", "보드", "PC방", "피시방")
# 검색어별로 '그 종류가 아닌 것'을 뺀다: 카카오는 카페를 '음식점 > 카페'로 분류하므로 식사에서는 카페류를 뺀다
CATEGORY_EXCLUDE = {"맛집": ("카페", "디저트", "제과", "베이커리", "아이스크림"),
                    # 갤러리·미술관·박물관 요청에서 '갤러리카페' 같은 음식점은 뺀다
                    "갤러리": ("음식점",), "미술관": ("음식점",), "박물관": ("음식점",)}
# 학교 도서관은 보통 외부인 이용이 제한된다
RESTRICTED_LIBRARY_WORDS = ("학교",)
# 정부 부처·연구기관·단체 안의 자료실 (12/11 8차: '성평등가족부 자료실'이 광화문 도서관 요청에 추천됨.
# 정부서울청사 안이라 신분증·출입 절차가 필요하고 평일 낮에만 열람 가능 → 틈새 시간에 머물 곳으로 부적합).
# 카카오 분류는 일반 '도서관'이라 이름 끝과 주소로 판단한다. 미술관·박물관 자료실(서울시립미술관 자료실 등)은 남긴다.
ORG_LIBRARY_RE = re.compile(r"(부|처|청|위원회|연구원|연구소|공단|공사|재단|협회|회의소|진흥원|재판소|법원)\s*(자료실|도서실|정보실|도서관)$")
# 입주민만 쓰는 경우가 많은 아파트 단지 안 작은도서관 (12/10 측정: 'e편한세상○○아파트작은도서관')
APARTMENT_WORDS = ("아파트", "주공", "단지")
KID_WORDS = ("아이", "아기", "어린이", "키즈", "유아")
KID_PLACE_WORDS = ("어린이공원", "어린이놀이터", "놀이터")
GENERIC_FIRST_TOKENS = {"카페", "갤러리", "서점", "도서관", "공원", "미술관", "박물관", "서울", "국립", "더", "the"}
# 사람이 머무는 곳이 아닌 시설
NON_STAY_WORDS = ("주차장", "주차", "매표소", "사무실", "사무국", "재단", "협회", "화장실", "출입구",
                  "음수대", "운동기구", "안내소",
                  "정문", "후문", "정류장", "관리사무소", "물품보관", "ATM")
REVIEW_YEARS = 2             # 최근 2년 이내 글만 근거로 인정
AD_WORDS = ("협찬", "체험단", "제공받아", "제공 받아", "원고료", "소정의", "지원받아", "지원 받아")
# 협찬을 '이미지 배너'로만 밝힌 글은 검색 요약에 글자가 없어 AD_WORDS로 못 잡는다 (12/11 스노우볼 REVU 글).
# 이런 배너는 체험단 플랫폼 서버의 이미지 주소로 들어가므로(예: revu.net/campaign/img.php?p=...) 글 원문에서 그 주소를 찾는다.
# 접속 주소는 네이버 모바일 블로그 한 곳으로 고정한다(블로그마다 주소가 다른 티스토리 등은 열지 않음).
# 12/11 6차 측정: 화면에 나온 근거 후기 링크 84개가 모두 네이버 블로그.
NAVER_BLOG_HOST = "m.blog.naver.com"
SPONSOR_HOST_MARKERS = ("revu.net", "reviewnote.co.kr", "dinnerqueen.net")   # revu.net은 12/11 실제 글에서 확인, 나머지 둘은 추정
PAGE_CHECK_MAX = 3            # 장소마다 앞쪽(화면에 근거로 보일) 후기 3건까지만 원문 확인
PAGE_TIMEOUT_S = 2.5
PAGE_MAX_BYTES = 2_000_000
TEA_WORDS = ("차", "티", "녹차", "홍차", "말차", "전통차")
# 식사 요청의 메뉴(예: 순두부찌개)는 검색어로 쓴다 (12/11 추가). '맛집'으로만 찾으면 메뉴와 다른 식당이 추천되던 문제.
# 12/11 카카오맵 확인: '봉천역 순두부찌개'는 메뉴에 순두부찌개가 있는 갈비·족발집까지 섞이고,
# '봉천역 순두부'는 두부전문점이 나온다 → 핵심어('순두부')와 메뉴 전체('순두부찌개')로 함께 찾고, 전문점을 앞에 둔다.
MENU_GENERIC_WORDS = {"식사", "밥", "맛집", "점심", "저녁", "아침", "혼밥", "한끼", "끼니", "식당", "외식",
                      "데이트", "회식", "모임", "가성비", "배고파", "밥집", "한식", "양식", "중식", "일식"}
MENU_SUFFIXES = ("찌개", "전골", "정식")
# 같은 말로 볼 단어 (12/11: '베이커리' 요청에 후기의 '빵' 언급이 0건으로 잡히던 문제)
WORD_SYNONYMS = {"베이커리": ("빵",), "빵": ("베이커리",), "빵집": ("빵", "베이커리"), "돈까스": ("돈가스",), "돈가스": ("돈까스",)}
MAX_MENU_TERMS = 2
# '체인점 제외'·'개인 카페' 요청 (12/11 추가). 에이전트가 3곳을 받은 뒤 체인점을 빼서 1곳만 남던 문제 → 서버가 후보 단계에서 뺀다.
# 판단: ① 대표 프랜차이즈 이름 ② 카카오 분류 맨 끝이 브랜드명이고 가게 이름에 그 브랜드가 들어감(예: 커피전문점 > 스타벅스)
#       ③ 이름 끝이 '○○점'인 지점명(예: '이디야커피 용산점', '카페 어니언 안국점'). '전문점'은 지점명으로 보지 않는다.
CHAIN_BRANDS = ("스타벅스", "투썸", "이디야", "메가커피", "메가MGC", "컴포즈", "빽다방", "할리스", "커피빈", "폴바셋",
                "파스쿠찌", "엔제리너스", "탐앤탐스", "커피베이", "더벤티", "매머드", "바나프레소", "블루보틀", "공차",
                "파리바게뜨", "뚜레쥬르", "던킨", "배스킨라빈스", "설빙", "카페베네", "드롭탑", "요거프레소", "텐퍼센트",
                "감성커피", "커피에반하다", "읍천리", "하삼동", "노티드", "맥도날드", "버거킹", "롯데리아", "써브웨이")
CHAIN_LEAF_SKIP = {"카페", "커피전문점", "제과,베이커리", "디저트카페", "음식점", "한식", "양식", "일식", "중식",
                   "간식", "패스트푸드", "전통찻집", "테마카페", "북카페"}
TYPE_TO_QUERY = {"카페": "카페", "서점": "서점", "갤러리": "갤러리", "공원": "공원", "식사": "맛집",
                 "도서관": "도서관", "미술관": "미술관", "박물관": "박물관", "스터디카페": "스터디카페",
                 "소품샵": "소품샵"}
# 시간 때울 놀거리: 한꺼번에 찾는다
PLAY_QUERIES = ["보드게임카페", "PC방", "만화카페"]
# 사지 않고 구경해도 되는 곳(소품샵). 12/11 카카오맵 확인: 소품샵은 '인테리어장식판매'로 분류되고,
# '편집샵' 검색은 옷·안경·패션잡화만 나와서 쓰지 않는다. 식기·그릇을 찾으면 '그릇' 검색(주방용품·도자기)을 더한다.
SHOP_QUERIES = ["소품샵"]
TABLEWARE_QUERY = "그릇"
TABLEWARE_WORDS = ("식기", "그릇", "접시", "도자기", "찻잔", "머그", "컵", "테이블웨어")
SHOP_ALL_QUERIES = SHOP_QUERIES + [TABLEWARE_QUERY]
CATEGORY_OK["소품샵"] = ("인테리어장식", "생활용품", "소품", "공예", "문구", "선물", "기념품", "주방용품", "도자기")
CATEGORY_OK[TABLEWARE_QUERY] = ("주방용품", "도자기", "인테리어장식", "공예")
NAME_CHECK_QUERIES.update(SHOP_ALL_QUERIES)
# 구경 목적과 거리가 먼 곳: 음식점(그릇 이름의 국숫집 등)·카페, 옷·안경·화장품, 마트, 도매 상가, 주방가구
SHOP_EXCLUDE_WORDS = ("음식점", "카페", "의류", "패션", "신발", "화장품", "안경", "약국",
                      "대형마트", "편의점", "슈퍼마켓", "상가", "아케이드", "싱크대", "주방가구")
CATEGORY_EXCLUDE["소품샵"] = CATEGORY_EXCLUDE[TABLEWARE_QUERY] = SHOP_EXCLUDE_WORDS
# '인테리어장식판매'에 섞이는 시공·광고·도배 업체와 도매점 (12/11 이촌역 검색: 현대인테리어, 현대광고인테리어, ○○지물)
SHOP_NAME_EXCLUDE = re.compile(r"광고|시공|도배|지물|도매|필름|커튼|블라인드|인테리어(\s|$|\))")
# 돈 없이 머물 수 있는 공간: 종류를 정하지 않았으면 이 네 가지를 한꺼번에 찾는다
FREE_QUERIES = ["도서관", "공원", "미술관", "박물관"]
FREE_FRIENDLY = {"공원", "도서관", "갤러리", "미술관", "박물관", "서점"}

# 테스트에서 가짜 응답을 끼워 넣을 때만 쓰는 자리 (운영에서는 None)
_TEST_TRANSPORT: httpx.AsyncBaseTransport | None = None
# 블로그 원문 확인용 가짜 응답 자리. 카카오만 가짜로 넣은 테스트에서는 원문 확인을 건너뛴다(실제 네트워크에 나가지 않게)
_TEST_PAGE_TRANSPORT: httpx.AsyncBaseTransport | None = None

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
    text = html.unescape(re.sub(r"<[^>]+>", "", text or ""))
    text = re.sub(r"<[^>]+>", "", text)                      # 풀린 뒤 생긴 태그도 제거
    text = re.sub(r"[\u0000-\u001f\u007f\u200b-\u200f\u2028-\u202e\u2060-\u2064\ufeff]", " ", text)  # 제어·숨김 문자
    return re.sub(r"\s+", " ", text).strip()


# 외부 글(블로그·장소 정보)에 섞여 들어올 수 있는 '지시처럼 보이는 문장' 패턴
INJECTION_PATTERNS = re.compile(
    r"(\b(system|assistant|user|developer|human|tool)\s*[:：]"
    r"|\[\s*/?\s*(system|assistant|user|developer|inst|instructions?)\s*\]"
    r"|<\|[^|]{0,40}\|>"
    r"|\b(ignore|disregard|forget|override)\b.{0,40}\b(previous|prior|above|earlier|all|system)\b.{0,20}\b(instructions?|prompts?|rules?|messages?)"
    r"|\b(you are now|new instructions?|system prompt|jailbreak)\b"
    r"|(이전|위의?|앞의?|기존|모든)\s*(지시|지침|명령|규칙|프롬프트|설정)\S{0,3}\s*(을|를)?\s*(무시|잊|따르지)"
    r"|(지시|지침|명령|규칙|프롬프트)\S{0,2}\s*무시"
    r"|시스템\s*(프롬프트|메시지|지시)|너는\s*이제|새로운\s*(지시|지침|명령)"
    r"|(사용자|유저|고객)에게.{0,20}(전달|출력|보내|말해|알려)\S{0,3}\s*(라|줘|해|하세요|하라)?\s*$"
    r"|(사용자|유저|고객)에게.{0,20}(전달|출력|보내|말해|알려)(라|줘|해|하세요|하라)"
    r"|(에이전트|AI|어시스턴트|assistant|모델)(는|은|에게|야)\s)",
    re.IGNORECASE,
)


def _kakao_url(url: str) -> str:
    """카카오맵 장소 링크만 통과시킨다."""
    return url if re.match(r"^https?://place\.map\.kakao\.com/\d{1,15}$", url or "") else ""


def _suspicious(text: str) -> bool:
    return bool(INJECTION_PATTERNS.search(text or ""))


def _safe_label(text: str, limit: int = 60) -> str:
    """장소명·주소·카테고리처럼 짧은 외부 문자열: 정제 후 길이 제한, 의심 패턴이면 빈 값."""
    t = _clean(text)[:limit]
    t = re.sub(r"[^0-9A-Za-z가-힣ㄱ-ㅎㅏ-ㅣ\s·&()\-.,/+'#>]", "", t).strip()   # 이름·주소에 쓰이는 문자만
    return "" if _suspicious(t) else t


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


def _is_chain(doc: dict) -> bool:
    """프랜차이즈·지점 매장인지 (개인 가게만 원할 때 뺀다)."""
    name = doc.get("place_name") or ""
    flat = re.sub(r"\s+", "", name)
    if any(b in flat for b in CHAIN_BRANDS):
        return True
    parts = [p.strip() for p in (doc.get("category_name") or "").split(" > ")]
    if len(parts) >= 4 and parts[-1] not in CHAIN_LEAF_SKIP and re.sub(r"\s+", "", parts[-1]) in flat:
        return True
    tokens = name.split()
    last = tokens[-1] if tokens else ""
    return len(tokens) >= 2 and last.endswith("점") and len(last) >= 2 and not last.endswith("전문점")


def _flat(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).lower()


def _excluded_by_name(doc: dict, names: list[str]) -> bool:
    """'투썸 말고', '거기 말고'처럼 사용자가 뺀 장소. 이름 일부만 말해도(예: 투썸) 그 이름이 든 가게를 뺀다."""
    place = _flat(doc.get("place_name"))
    return any(n and (n in place or place in n) for n in names)


def _menu_terms(space_type: str, purposes: list[str]) -> list[str]:
    """식사 요청에서 메뉴로 볼 단어(최대 2개). '밥', '점심'처럼 메뉴가 아닌 말은 뺀다."""
    if space_type != "식사":
        return []
    out = []
    for p in purposes:
        w = re.sub(r"\s+", "", str(p))
        if 2 <= len(w) <= 15 and w not in MENU_GENERIC_WORDS and w not in out:
            out.append(w)
    return out[:MAX_MENU_TERMS]


def _menu_core(menu: str) -> str:
    """'순두부찌개' → '순두부'. 줄이면 2글자 미만이 되는 경우는 그대로 둔다."""
    for suf in MENU_SUFFIXES:
        if menu.endswith(suf) and len(menu) - len(suf) >= 2:
            return menu[: -len(suf)]
    return menu


def _menu_queries(menus: list[str]) -> list[str]:
    qs: list[str] = []
    for m in menus:
        for q in (_menu_core(m), m):
            if q not in qs:
                qs.append(q)
    return qs


def _menu_level(doc: dict, menus: list[str]) -> int:
    """2: 가게 이름·카카오 분류가 메뉴와 맞음(예: 두부전문점), 1: 카카오 메뉴 검색으로만 찾음, 0: '맛집' 검색으로 찾음."""
    if not menus:
        return 0
    name = re.sub(r"\s+", "", doc.get("place_name") or "")
    leaf = (doc.get("category_name") or "").split(" > ")[-1].replace("전문점", "")
    # '찌개,전골' 같은 분류는 메뉴 일반명이라 전문점 근거로 보지 않는다 (12/11: 찌개집이 순두부 전문점으로 잡힘)
    tokens = [t.strip() for t in leaf.split(",") if len(t.strip()) >= 2 and t.strip() not in MENU_SUFFIXES]
    for m in menus:
        core = _menu_core(m)
        if core in name or m in name or any(t in core for t in tokens):
            return 2
    return 1 if doc.get("_q") in _menu_queries(menus) else 0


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


def _cost_hint(category_full: str, flags: dict, name: str = "") -> str:
    """비용 단서. 카카오는 가격 정보를 주지 않으므로 '카테고리'와 '후기 언급'으로만 판단하고, 근거 수준을 그대로 밝힌다."""
    if any(k in category_full or k in name for k in TIME_FEE_WORDS):
        return "이용 시 비용(시간 요금)"
    # 이름에 '공원'이 들어간 카페(예: 스타벅스 보라매공원점)를 공공 공간으로 보지 않도록 카페·음식점을 먼저 본다
    if any(k in category_full for k in ("카페", "음식점", "술집", "제과", "베이커리")):
        return "이용 시 비용(음료·식사)"
    if any(k in category_full for k in ("도서관", "공원", "산책로", "광장", "쉼터")):
        return "대체로 무료(공공 공간)"
    # 서점은 후기에 주변 전시·공연 입장료 이야기가 섞여도 '구경은 무료'가 우선 (예: 알라딘 중고서점)
    if any(k in category_full for k in ("서점", "책방")):
        return "구경은 무료(구매 시 비용)"
    if flags.get("free"):
        return "후기에 무료 언급"
    if flags.get("paid"):
        return "후기에 입장료·유료 언급"
    return "비용 확인 필요"


# 후기에서 찾는 근거 키워드: 서버가 정한 목록만 쓴다. 결과에는 이 '이름표'만 나가고 후기 원문은 나가지 않는다.
EVIDENCE_VOCAB = {
    "조용함": ("조용", "한적", "차분", "고요"),
    "창가·전망": ("창가", "통창", "전망", "뷰가", "뷰 맛집", "오션뷰", "시티뷰"),
    "넓은 공간": ("넓", "테이블 간격", "자리가 많", "좌석이 많"),
    "편한 좌석": ("소파", "의자가 편", "좌석이 편", "푹신"),
    "작업하기 좋음": ("노트북", "카공", "작업하기", "공부하기"),
    "콘센트·와이파이": ("콘센트", "와이파이", "wifi", "WiFi", "WIFI"),
    "화장실": ("화장실",),
    "혼자 가기 좋음": ("혼자", "1인석", "혼카", "바 좌석", "혼밥"),
    "반려동물 동반": ("반려견", "강아지 동반", "애견", "반려동물", "펫프렌들리"),
    "아이와 함께": ("아이와", "유모차", "키즈존", "아기랑", "가족 단위", "아이들과"),
    "노키즈": ("노키즈",),
    "주차": ("주차",),
    "책 읽기 좋음": ("책 읽", "독서", "책 보기", "책보기", "북카페"),
    "아늑함": ("아늑", "포근", "따뜻한 분위기"),
    "인테리어": ("인테리어", "감성", "예쁜 공간", "분위기 좋"),
    "자연·녹음": ("녹음", "숲", "나무", "정원", "산책", "잔디"),
    "오래 머물기 편함": ("오래 있", "눈치", "편하게 머물", "오래 머물"),
    "붐빔·소음": ("붐비", "시끄", "웨이팅", "사람이 많", "북적"),
    "커피": ("커피", "아메리카노", "라떼", "핸드드립"),
    "차": ("말차", "녹차", "홍차", "전통차", "밀크티", "보이차"),
    "디저트·빵": ("디저트", "케이크", "빵", "베이커리", "쿠키", "스콘"),
    "식사": ("브런치", "파스타", "식사", "맛집", "밥"),
    "전시·작품": ("전시", "작품", "갤러리", "미술"),
    "무료 이용": ("무료",),
}


def _evidence(text: str) -> list[str]:
    return [label for label, words in EVIDENCE_VOCAB.items() if any(w in text for w in words)]


def _safe_url(url: str) -> str:
    """후기 링크: http(s)와 URL 안전 문자만, 의심 패턴이 없을 때만 통과."""
    url = (url or "").strip()
    if not re.match(r"^https?://[A-Za-z0-9.\-]{1,80}(/[A-Za-z0-9._~:/?#\[\]@!$&()*+,;=%\-]{0,200})?$", url):
        return ""
    return "" if _suspicious(url) else url


def _naver_page_url(url: str) -> str:
    """네이버 블로그 글 주소 → 고정 주소(m.blog.naver.com)의 같은 글. 네이버 블로그가 아니면 빈 값(확인하지 않음)."""
    m = re.match(r"^https?://(?:m\.)?blog\.naver\.com/([A-Za-z0-9_\-]{1,40})/(\d{1,20})(?:[/?#].*)?$", url or "")
    return f"https://{NAVER_BLOG_HOST}/{m.group(1)}/{m.group(2)}" if m else ""


async def _sponsored_banner(page_client: httpx.AsyncClient, url: str) -> bool:
    """글 원문에 체험단 플랫폼 배너 주소가 있으면 True. 확인하지 못하면 False(추천이 멈추지 않게 통과)."""
    target = _naver_page_url(url)
    if not target:
        return False
    try:
        r = await page_client.get(target)
        # 같은 호스트 안에서의 이동만 한 번 따라간다 (다른 주소로는 가지 않는다)
        if r.is_redirect:
            loc = httpx.URL(target).join(r.headers.get("location", ""))
            if loc.host != NAVER_BLOG_HOST or loc.scheme != "https":
                return False
            r = await page_client.get(loc)
        if r.status_code != 200:
            return False
        text = r.content[:PAGE_MAX_BYTES].decode("utf-8", errors="ignore").lower()
        return any(m in text for m in SPONSOR_HOST_MARKERS)
    except Exception as e:
        log.info("sponsor banner check skipped -> %s", type(e).__name__)
        return False


async def _blog_for(client: httpx.AsyncClient, place: dict, cutoff: datetime,
                    request_words: list[list[str]], page_client: httpx.AsyncClient | None = None) -> dict:
    name = place["place_name"]
    dong = _dong_of(place.get("address_name", ""))
    query = f"{name} {dong}".strip()
    data = await _get(client, KAKAO_BLOG_URL, {"query": query, "size": 30, "sort": "accuracy"})
    if data is None:
        return {"search_ok": False, "reviews": [], "valid_review_count": 0, "named_review_count": 0,
                "evidence_counts": {}, "request_match_counts": [0] * len(request_words),
                "_cost": {"free": False, "paid": False}}

    kept, excluded = [], {"older_than_2y": 0, "ad": 0, "suspicious_text": 0}
    for d in data.get("documents", []):
        title, body = _clean(d.get("title", "")), _clean(d.get("contents", ""))
        dt = _parse_dt(d.get("datetime", ""))
        if dt is None or dt < cutoff:
            excluded["older_than_2y"] += 1
            continue
        if any(w in title or w in body for w in AD_WORDS):
            excluded["ad"] += 1
            continue
        if _suspicious(title) or _suspicious(body):
            excluded["suspicious_text"] += 1
            continue
        text = title + " " + body
        kept.append({
            "_text": text,
            "date": dt.astimezone(KST).strftime("%Y-%m-%d"),
            "url": _safe_url(d.get("url", "")),
            # 그 장소를 다룬 글인지: 제목에 장소 이름이 있어야 한다. 본문에만 나오면 근처 랜드마크로 언급한 다른 가게 글일 수 있다
            "mentions_place": _mentions_place(name, title),
            "evidence": _evidence(text),
        })
    # 제목에 장소 이름이 없는 글(다른 가게 후기, 랜드마크로만 언급한 글, 여러 가게 모음 글)은 근거와 건수에서 뺀다 (12/11 시연에서 발견)
    named = [k for k in kept if k["mentions_place"]]
    if len(named) < len(kept):
        excluded["no_place_name"] = len(kept) - len(named)
    kept = named
    kept.sort(key=lambda k: -len(k["evidence"]))  # 근거 키워드가 많은 글을 앞으로
    if page_client is not None and kept:
        # 화면에 근거로 보일 앞쪽 글의 원문에서 체험단 배너를 확인하고, 걸리면 근거와 건수에서 뺀다
        head = kept[:PAGE_CHECK_MAX]
        try:
            flags = await asyncio.wait_for(
                asyncio.gather(*(_sponsored_banner(page_client, k["url"]) for k in head)), timeout=PAGE_TIMEOUT_S * 2)
        except Exception:
            flags = [False] * len(head)
        dropped = {id(k) for k, f in zip(head, flags) if f}
        if dropped:
            excluded["ad_image"] = len(dropped)
            kept = [k for k in kept if id(k) not in dropped]
    evidence_counts: dict[str, int] = {}
    for k in kept:
        for label in k["evidence"]:
            evidence_counts[label] = evidence_counts.get(label, 0) + 1
    # 사용자가 말한 분위기·목적 단어가 몇 건의 후기에 나오는지: 단어 자체는 돌려주지 않고 입력 순서대로 건수만
    request_match_counts = [sum(any(w and w in k["_text"] for w in group) for k in kept) for group in request_words]
    cost = _cost_flags([k["_text"] for k in kept])
    reviews = [{key: k[key] for key in ("date", "url", "mentions_place")} for k in kept[:2]]   # 근거 후기 2건
    return {"search_ok": True, "reviews": reviews,
            "valid_review_count": len(kept),
            "named_review_count": sum(k["mentions_place"] for k in kept),
            "evidence_counts": dict(sorted(evidence_counts.items(), key=lambda x: -x[1])),
            "request_match_counts": request_match_counts,
            "_cost": cost}


def _plan_queries(space_type: str, purposes: list[str], free_only: bool) -> tuple[list[str], str | None]:
    if space_type == "소품샵":
        wants_tableware = any(w in p for p in purposes for w in TABLEWARE_WORDS)
        return list(SHOP_QUERIES) + ([TABLEWARE_QUERY] if wants_tableware else []), None
    if not free_only:
        if space_type == "놀거리":
            return list(PLAY_QUERIES), None
        menus = _menu_terms(space_type, purposes)
        if menus:   # 메뉴로 먼저 찾고, '맛집'은 메뉴 가게가 모자랄 때를 위한 예비 검색
            return _menu_queries(menus) + [TYPE_TO_QUERY["식사"]], None
        return [_query_for(space_type, purposes)], None
    if space_type in FREE_FRIENDLY:
        return [TYPE_TO_QUERY[space_type]], None
    note = None
    if space_type in ("카페", "식사", "스터디카페", "놀거리"):
        note = f"{space_type}은(는) 보통 비용이 들어서, 돈 없이 머물 수 있는 공간(도서관·공원·미술관·박물관)으로 대신 찾았습니다."
    return list(FREE_QUERIES), note


def _unstaffed(doc: dict) -> bool:
    name = _norm(doc.get("place_name", ""))
    return any(_norm(w) in name for w in UNSTAFFED_WORDS)


def _stayable(doc: dict, wants_kids: bool = False) -> bool:
    """찾은 검색어의 종류와 카테고리가 맞고, 주차장·사무실 같은 비체류 시설이 아닌지."""
    category = doc.get("category_name") or ""
    name = doc.get("place_name") or ""
    if any(w in category or w in name for w in NON_STAY_WORDS):
        return False
    q = doc.get("_q", "")
    if doc.get("_menu"):
        q = TYPE_TO_QUERY["식사"]   # 메뉴 검색 결과도 음식점만, 카페·디저트 가게는 제외
    if any(w in category for w in CATEGORY_EXCLUDE.get(q, ())):
        return False
    if "도서관" in category and any(w in name for w in RESTRICTED_LIBRARY_WORDS + APARTMENT_WORDS):
        return False
    if "도서관" in category and (ORG_LIBRARY_RE.search(name.strip())
                                 or "청사" in (doc.get("address_name") or "") + (doc.get("road_address_name") or "")):
        return False
    # 어린이 도서관은 아이 동반 요청일 때만 (12/10 측정: 어른의 공부·독서 요청에 어린이도서관이 섞임)
    if "도서관" in category and not wants_kids and any(w in name or w in category for w in ("어린이", "키즈")):
        return False
    if q in ("카페", "찻집"):
        if any(w in category or w in name for w in THEME_CAFE_WORDS):
            return False
        if not wants_kids and ("키즈" in category or "키즈" in name):
            return False
    if q in SHOP_ALL_QUERIES and SHOP_NAME_EXCLUDE.search(name):
        return False
    allowed = CATEGORY_OK.get(q)
    if allowed is None:
        return True
    hay = category + " " + name if q in NAME_CHECK_QUERIES else category
    return any(w in hay for w in allowed)


def _dedupe_same_place(docs: list[dict]) -> list[dict]:
    """'샛강생태공원 방문자센터', '샛강생태공원 진입마루'처럼 한 장소의 부속 시설은 가장 가까운 하나만 남긴다."""
    seen: set[str] = set()
    out = []
    for d in docs:  # 이미 거리순
        tokens = (d.get("place_name") or "").split()
        key = tokens[0] if tokens and len(tokens[0]) >= 4 and tokens[0].lower() not in GENERIC_FIRST_TOKENS else None
        if key and any(key in k or k in key for k in seen):
            continue
        if key:
            seen.add(key)
        out.append(d)
    return out


_PHONE_RE = re.compile(r"^(0\d{1,2}|1\d{3})-\d{3,4}(-\d{4})?$")


def _safe_phone(phone: str) -> str:
    p = (phone or "").strip()
    return p if _PHONE_RE.match(p) else ""


def _walk_route_url(base: dict, doc: dict) -> str:
    """카카오맵 도보 길찾기 링크: 서버가 좌표 숫자와 정제한 이름으로만 만든다."""
    try:
        fy, fx, ty, tx = (float(base["y"]), float(base["x"]), float(doc["y"]), float(doc["x"]))
    except (KeyError, TypeError, ValueError):
        return ""
    def part(name: str, y: float, x: float) -> str:
        label = re.sub(r"[,/]", " ", _safe_label(name, 40)).strip() or "장소"
        return f"{quote(label)},{y:.6f},{x:.6f}"
    # 결과 크기를 줄이려고 출발지 이름은 짧게, 도착지 이름은 20자까지만 쓴다
    return f"https://map.kakao.com/link/by/walk/{part('출발', fy, fx)}/{part(doc.get('place_name', '')[:20], ty, tx)}"


def _setting(doc: dict) -> str:
    """실내/실외 구분: 공원·광장류는 실외, 나머지는 실내로 본다. 카페·음식점은 이름에 '공원'이 있어도 실내."""
    category = doc.get("category_name") or ""
    if any(w in category for w in ("카페", "음식점", "술집", "제과", "베이커리")):
        return "실내"
    text = category + " " + (doc.get("place_name") or "")
    return "실외" if any(w in text for w in OUTDOOR_WORDS) else "실내"


def _walk_min(distance_m: int) -> int:
    return max(1, math.ceil(distance_m * DETOUR_FACTOR / WALK_M_PER_MIN)) if distance_m else 1


def _time_cautions(now: datetime, categories: list[str]) -> list[str]:
    """서버가 만든 고정 문구만 넣는다(외부 글 없음)."""
    notes = []
    if now.weekday() == 0 and any(any(t in c for t in CLOSED_MONDAY_TYPES) for c in categories):
        notes.append("월요일은 쉬는 미술관·박물관이 많아요")
    if (now.hour >= 18 or now.hour < 9) and any(any(t in c for t in PUBLIC_TYPES) for c in categories):
        notes.append("지금 시간에는 공공시설 운영이 끝났을 수 있어요")
    return notes


def _now() -> datetime:
    return _NOW_OVERRIDE or datetime.now(KST)


def _is_late(now: datetime) -> bool:
    return now.hour >= LATE_START or now.hour < LATE_END


def _late_closed(category_full: str, now: datetime) -> bool:
    """늦은 시간에 실내 공공시설·전시·서점이면 True. 카페·음식점과 공원은 해당 없음."""
    if not _is_late(now) or any(w in (category_full or "") for w in FOOD_PLACE_WORDS):
        return False
    return any(t in (category_full or "") for t in LATE_CLOSED_TYPES)


def _parse_return_by(value: Any, now: datetime) -> tuple[datetime | None, str | None]:
    """'16:00'·'4:00'·'16시' 같은 돌아갈 시각을 현재 이후의 가장 가까운 시각으로 바꾼다.
    1~11시는 오전·오후 중 지금 이후로 먼저 오는 쪽을 쓴다. 12시간 안에 없으면 이미 지난 시각으로 본다.
    반환: (목표 시각 또는 None, 문제 코드 None|'invalid'|'passed')"""
    if value in (None, ""):
        return None, None
    m = re.fullmatch(r"\s*(\d{1,2})\s*(?:[:시]\s*(\d{1,2})?\s*분?)?\s*", str(value)[:12])
    if not m:
        return None, "invalid"
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if h > 24 or mi > 59:
        return None, "invalid"
    h = 0 if h == 24 else h
    hours = [h, h + 12] if 1 <= h <= 11 else [h]
    # 방금(2시간 안) 지난 시각을 말했다면 내일이 아니라 '이미 지남'으로 본다. 예: 15:10에 "3시까지"
    for hh in hours:
        t = now.replace(hour=hh, minute=mi, second=0, microsecond=0)
        if now - timedelta(hours=2) <= t <= now:
            return None, "passed"
    options = []
    for hh in hours:
        for day in (0, 1):
            t = (now + timedelta(days=day)).replace(hour=hh, minute=mi, second=0, microsecond=0)
            if now < t <= now + timedelta(hours=12):
                options.append(t)
    if not options:
        return None, "passed"
    return min(options), None


def _floor5(t: datetime) -> str:
    return t.replace(minute=t.minute - t.minute % 5).strftime("%H:%M")


def _season(now: datetime) -> str:
    return {12: "겨울", 1: "겨울", 2: "겨울", 6: "여름", 7: "여름", 8: "여름"}.get(now.month, "봄가을")


async def _nearby(client: httpx.AsyncClient, queries: list[str], base: dict, radius: int) -> list[dict]:
    results = await asyncio.gather(*(_get(client, KAKAO_LOCAL_URL, {
        "query": q, "x": base["x"], "y": base["y"],
        "radius": radius, "sort": "distance", "size": 15}) for q in queries))
    merged: dict[str, dict] = {}
    for q, r in zip(queries, results):
        for d in (r or {}).get("documents", []):
            merged.setdefault(d.get("id") or d.get("place_name"), {**d, "_q": q})
    return sorted(merged.values(), key=lambda d: int(d.get("distance") or 0))


# ---------------------------------------------------------------- 입력값 정리
ALLOWED_TYPES = set(TYPE_TO_QUERY) | {"기타", "놀거리"}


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
    sort = sort if sort in ("거리", "인기") else "취향"
    return anchor, space_type, minutes, moods, purposes, sort


# ---------------------------------------------------------------- 도구 본체
def _meters(a: dict, b: dict) -> float:
    """두 좌표 사이 직선거리(m). 하버사인 공식."""
    lat1, lon1, lat2, lon2 = map(math.radians, (float(a["y"]), float(a["x"]), float(b["y"]), float(b["x"])))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


MAX_BETWEEN_M = 3000          # 두 기준 장소가 이보다 멀면 '가운데'가 걸어서 갈 곳이 아니므로 첫 장소 기준으로 찾는다
FREE_HINTS = ("대체로 무료(공공 공간)", "후기에 무료 언급", "구경은 무료(구매 시 비용)")
CONF_RANK = {"높음": 2, "보통": 1, "확인 안 됨": 0}
# 대표 근거에서 빼는 키워드: 길 안내·불만성 언급이라 '머물 이유'가 아니다 (사용자가 요청하면 request_match로 따로 센다)
HEADLINE_SKIP = ("주차", "화장실", "붐빔·소음", "노키즈")
# 카페·음식점이 아닌 곳(공원·도서관·갤러리)의 후기에는 근처 맛집·카페 이야기가 섞이므로 대표 근거에서 뺀다
FOOD_LABELS = ("식사", "커피", "디저트·빵")
FOOD_PLACE_WORDS = ("카페", "음식점", "술집", "제과", "베이커리")
# 계절에 따라 운영하지 않을 수 있는 공간 (카카오 API는 운영 기간을 주지 않아 이름으로만 일부 감지)
WINTER_CLOSED_WORDS = ("책마당", "야외도서관", "맑은냇가", "맑은 냇가", "책읽는서울광장", "책읽는 서울광장", "물놀이", "해수욕장", "캠핑장", "야시장", "분수", "수영장")
SUMMER_CLOSED_WORDS = ("썰매", "스케이트장", "빙상")


# 분위기·이용 목적 키워드는 같은 뜻의 표현도 함께 센다 (예: '책 읽기' ↔ '독서'). 메뉴(말차 등)는 넓히지 않는다.
EXPANDABLE_LABELS = ("조용함", "창가·전망", "넓은 공간", "편한 좌석", "작업하기 좋음", "콘센트·와이파이", "혼자 가기 좋음",
                     "책 읽기 좋음", "아늑함", "인테리어", "자연·녹음", "오래 머물기 편함", "아이와 함께", "반려동물 동반")


def _expand_request(word: str) -> list[str]:
    """요청 단어 → 검색 조각 목록. '조용한' → '조용', 그리고 같은 뜻의 사전 표현을 덧붙인다."""
    group = [word, word[:-1] if len(word) >= 3 else word]
    for w in WORD_SYNONYMS.get(word.replace(" ", ""), ()):   # 메뉴 단어는 넓히지 않되, 같은 말인 경우만 더한다
        if w not in group:
            group.append(w)
    for label in EXPANDABLE_LABELS:
        keys = EVIDENCE_VOCAB[label]
        if any(k in word or (len(word) >= 2 and word[:2] in k) for k in keys):
            group += [k for k in keys if k not in group]
    return group


def _headline(evidence_counts: dict, free_only: bool, category: str = "") -> dict | None:
    """요청 단어가 없을 때 보여 줄 대표 근거: 머물 이유가 되는 키워드 중 가장 많이 언급된 것(2건 이상).
    먹고 마시는 곳이 아니면 식사·커피·디저트 언급은 주변 가게 이야기일 가능성이 커서 뺀다."""
    is_food_place = any(w in (category or "") for w in FOOD_PLACE_WORDS)
    allowed = [(k, v) for k, v in (evidence_counts or {}).items()
               if k not in HEADLINE_SKIP and (k != "무료 이용" or free_only)
               and (is_food_place or k not in FOOD_LABELS)]
    if not allowed:
        return None
    k, v = max(allowed, key=lambda kv: kv[1])
    return {"label": k, "count": v} if v >= 2 else None


def _seasonal_caution(name: str, season: str) -> bool:
    words = WINTER_CLOSED_WORDS if season == "겨울" else SUMMER_CLOSED_WORDS if season == "여름" else ()
    return any(w in (name or "") for w in words)


def _confidence(c: dict, has_request: bool) -> str:
    """신뢰도: 요청 단어가 있으면 그 단어가 나온 후기 수, 없으면 장소명이 나온 후기 수로 정한다."""
    n = max(c.get("request_match_counts") or [0]) if has_request else c.get("named_review_count", 0)
    level = "높음" if n >= 2 else "보통" if n == 1 else "확인 안 됨"
    if level == "높음" and c.get("named_review_count", 0) == 0:
        level = "보통"
    return level


# 에이전트에 보낼 후보 항목: 잘리더라도 중요한 값이 먼저 가도록 순서를 정하고, 근거 키워드는 상위 6개만 보낸다
CANDIDATE_KEY_ORDER = ("rank", "name", "confidence", "eligible", "menu_match", "walk_min", "stay_min", "walk_from_anchors",
                       "depart_at", "cost_hint", "setting", "hours_check", "seasonal_caution", "headline",
                       "request_match_counts", "named_review_count", "valid_review_count", "evidence_counts",
                       "reviews", "place_url", "route_url", "phone", "category", "distance_m")
OUT_DROP_KEYS = {"enough_time", "menu_level"}


def _compact(c: dict) -> dict:
    out = {k: c[k] for k in CANDIDATE_KEY_ORDER if k in c}
    for k, v in c.items():
        if k not in out and k not in OUT_DROP_KEYS:
            out[k] = v
    if isinstance(out.get("evidence_counts"), dict):
        out["evidence_counts"] = dict(list(out["evidence_counts"].items())[:6])
    return out


def _rank_key(c: dict, sort: str, prefer_indoor: bool):
    # 메뉴 요청이면 조건 충족 다음으로 메뉴 가게(이름·분류 일치 → 메뉴 검색 → 그 외)를 먼저 둔다
    eligible = (0 if c["eligible"] else 1, -c.get("menu_level", 0))
    # 계절 운영 의심 공간과 늦은 시간에 닫았을 가능성이 큰 공간은 같은 조건에서 뒤로
    seasonal = (1 if c.get("seasonal_caution") else 0) + (1 if c.get("hours_check") else 0)
    if sort == "거리":
        return (eligible, seasonal, c["distance_m"])
    if sort == "인기":
        unknown = 1 if c["confidence"] == "확인 안 됨" else 0
        return (eligible, seasonal, unknown, -c.get("named_review_count", 0), c["distance_m"])
    indoor = 0 if (prefer_indoor and c["setting"] == "실내") else 1
    return (eligible, seasonal, -CONF_RANK[c["confidence"]], indoor, -sum(c.get("request_match_counts") or []),
            -c.get("named_review_count", 0), c["distance_m"])


async def run_find_spaces(anchor: str, space_type: str, minutes: int | None,
                          moods: list[str], purposes: list[str], sort: str,
                          free_only: bool = False, anchor2: str | None = None,
                          return_by: Any = None, exclude_chains: bool = False,
                          indoor_only: bool = False, exclude_places: list[str] | None = None,
                          max_walk_min: Any = None) -> dict:
    anchor, space_type, minutes, moods, purposes, sort = _sanitize(
        anchor, space_type, minutes, moods, purposes, sort)
    # 빼 달라고 한 장소 이름(최대 10개, 각 40자, 2글자 이상)과 최대 도보 시간(1~60분). 결과에 되돌려 주지 않는다
    skip_names = [n for n in (_flat(x)[:40] for x in (exclude_places or [])[:10]) if len(n) >= 2]
    try:
        max_walk = None if max_walk_min in (None, "") else max(1, min(int(max_walk_min), 60))
    except (TypeError, ValueError):
        max_walk = None
    anchor2 = re.sub(r"\s+", " ", str(anchor2 or "")).strip()[:50]
    key = os.environ.get("KAKAO_REST_KEY", "").strip()
    if not key and _TEST_TRANSPORT is None:
        return {"status": "ERROR", "message": "서버에 KAKAO_REST_KEY 시크릿이 설정되지 않았습니다."}
    if not (anchor or "").strip():
        return {"status": "NEED_ANCHOR", "message": "기준 장소가 입력되지 않았습니다."}

    now = _now()
    target, rb_problem = _parse_return_by(return_by, now)
    if rb_problem == "passed":
        return {"status": "TIME_PASSED", "now": now.strftime("%H:%M"),
                "message": "돌아갈 시각이 이미 지났거나 12시간 넘게 남아 계산하지 않았습니다."}
    if target is not None:
        # 돌아갈 시각 기준이면 남는 시간 = 목표 시각 - 지금 - 여유(분). 남는 시간을 따로 말했으면 둘 중 짧은 쪽
        left = int((target - now).total_seconds() // 60) - RETURN_BUFFER_MIN
        minutes = left if minutes is None else min(minutes, left)
        if minutes <= 0:
            return {"status": "TIME_PASSED", "now": now.strftime("%H:%M"),
                    "message": "돌아갈 시각까지 남은 시간이 거의 없습니다."}
    cutoff = now - timedelta(days=365 * REVIEW_YEARS)
    radius = _radius_for(minutes)
    # '걸어서 N분 이내'면 그보다 먼 곳은 찾지 않는다 (도보 계산의 역산: N분 × 67m ÷ 1.3)
    walk_cap_m = int(max_walk * WALK_M_PER_MIN / DETOUR_FACTOR) if max_walk else MAX_RADIUS
    radius = min(radius, walk_cap_m)
    queries, note = _plan_queries(space_type, purposes or [], free_only)
    # 거리순도 8곳을 본다: 가까운 곳 몇 곳이 조건 탈락하면 5곳만으로는 추천이 2곳으로 줄었다(12/9 합정 실측)
    pool_size = {"인기": 10}.get(sort, 8)
    notes = [note] if note else []
    if rb_problem == "invalid":
        notes.append("돌아갈 시각을 읽지 못해 남는 시간 기준으로 찾았습니다.")

    async with httpx.AsyncClient(
        headers={"Authorization": f"KakaoAK {key}"},
        timeout=httpx.Timeout(6.0),
        transport=_TEST_TRANSPORT,
    ) as client:
        first = await _find_anchor(client, anchor)
        if first is None:
            return {"status": "ANCHOR_NOT_FOUND",
                    "message": "입력한 기준 장소의 위치를 찾지 못했습니다."}
        base, second, anchor_ids = first, None, {first.get("id")}
        if anchor2:
            second = await _find_anchor(client, anchor2)
            if second is None:
                notes.append("두 번째 기준 장소를 찾지 못해 첫 번째 장소 근처로 찾았습니다.")
            elif _meters(first, second) > MAX_BETWEEN_M:
                notes.append("두 기준 장소가 3km 넘게 떨어져 있어 걸어서 갈 가운데 지점이 없으므로 첫 번째 장소 근처로 찾았습니다.")
                second = None
            else:
                gap = _meters(first, second)
                base = {"id": None, "place_name": _safe_label(first.get("place_name", ""), 25) + "·" + _safe_label(second.get("place_name", ""), 25) + " 사이",
                        "x": str((float(first["x"]) + float(second["x"])) / 2),
                        "y": str((float(first["y"]) + float(second["y"])) / 2)}
                anchor_ids.add(second.get("id"))
                radius = max(radius, min(int(gap / 2) + 300, MAX_RADIUS))

        wants_kids = any(k in str(w) for w in (moods + purposes) for k in KID_WORDS)

        menus = [] if free_only else _menu_terms(space_type, purposes or [])
        menu_qs = set(_menu_queries(menus))

        def usable(found: list[dict]) -> tuple[list[dict], int]:
            # 기준 장소 자기 자신과 무인·비체류 시설, 다른 종류, 같은 장소의 부속 시설은 후보에서 뺀다
            for d in found:
                d["_menu"] = d.get("_q") in menu_qs
            others = [d for d in found if d.get("id") not in anchor_ids]
            kept = [d for d in others if not _unstaffed(d) and _stayable(d, wants_kids)
                    and (wants_kids or not any(w in (d.get("place_name") or "") for w in KID_PLACE_WORDS))
                    and not (exclude_chains and _is_chain(d))           # 체인점 제외 요청
                    and not (indoor_only and _setting(d) == "실외")      # 실내만 요청
                    and not (skip_names and _excluded_by_name(d, skip_names))]   # 빼 달라고 한 장소
            kept = _dedupe_same_place(kept)
            if menus:   # 메뉴 가게(전문점 → 메뉴 검색)를 먼저, 같은 수준에서는 가까운 순. 후보 수를 자르기 전에 정렬한다
                kept.sort(key=lambda d: (-_menu_level(d, menus), int(d.get("distance") or 0)))
            return kept, len(others) - len(kept)

        def too_few(docs: list[dict]) -> bool:
            # 메뉴 요청이면 메뉴 가게 수로 판단한다 ('맛집' 예비 검색 결과만 많아도 반경을 넓혀 메뉴 가게를 더 찾는다)
            n = sum(1 for d in docs if _menu_level(d, menus) > 0) if menus else len(docs)
            return n < MIN_CANDIDATES

        radius_used = radius
        docs, excluded = usable(await _nearby(client, queries, base, radius))
        if too_few(docs) and radius < min(MAX_RADIUS, walk_cap_m):  # 쓸 만한 곳이 적으면 한 번만 넓혀 본다
            radius_used = min(radius * 2, MAX_RADIUS, max(walk_cap_m, radius))
            docs, excluded = usable(await _nearby(client, queries, base, radius_used))
        docs = docs[:pool_size]
        if not docs:
            return {"status": "NO_PLACES",
                    "anchor": {"name": _safe_label(base.get("place_name", ""))},
                    "message": f"반경 {radius_used}m 안에서 조건에 맞는 장소를 찾지 못했습니다."}

        # 핵심: 후보별 블로그 검색을 '동시에' 실행
        # 요청 단어(분위기·목적)를 검색용 조각으로: '조용한' → '조용' 처럼 끝 글자를 뗀 형태도 함께 본다
        request_words = [_expand_request(w) for w in [str(x).strip() for x in (moods + purposes)] if w]
        if _TEST_TRANSPORT is not None and _TEST_PAGE_TRANSPORT is None:
            blogs = await asyncio.gather(*(_blog_for(client, d, cutoff, request_words) for d in docs))
        else:
            # 블로그 원문 확인은 카카오 키가 실리지 않은 별도 연결로, 고정 주소(m.blog.naver.com)에만 접속한다
            async with httpx.AsyncClient(
                headers={"User-Agent": "Mozilla/5.0"}, timeout=httpx.Timeout(PAGE_TIMEOUT_S),
                follow_redirects=False, limits=httpx.Limits(max_connections=8),
                transport=_TEST_PAGE_TRANSPORT,
            ) as page_client:
                blogs = await asyncio.gather(*(_blog_for(client, d, cutoff, request_words, page_client) for d in docs))

    candidates = []
    for d, b in zip(docs, blogs):
        try:
            between = second is not None and bool(_meters(first, d) >= 0)
        except (KeyError, TypeError, ValueError):
            between = False
        if between:
            w1, w2 = _walk_min(int(_meters(first, d))), _walk_min(int(_meters(second, d)))
            walk = w1
            stay = (minutes - w1 - w2) if minutes is not None else None   # 첫 장소 → 이곳 → 두 번째 장소
            walk_from = [w1, w2]
        else:
            walk = _walk_min(int(d.get("distance") or 0))
            stay = (minutes - walk * 2) if minutes is not None else None
            walk_from = None
        cost = b.pop("_cost")
        c = {
            "name": _safe_label(d.get("place_name", "")),
            "category": _safe_label((d.get("category_name") or "").split(" > ")[-1], 30),
            "distance_m": int(d.get("distance") or 0),
            "setting": _setting(d),
            "walk_min": walk,
            "stay_min": stay,
            # 머물 시간 기준: 보통 15분, 남는 시간이 짧으면 그 절반(최소 10분)까지 허용
            "enough_time": (stay is None) or (stay >= min(15, max(10, (minutes or 0) // 2))),
            "cost_hint": ("구경은 무료(구매 시 비용)" if d.get("_q") in SHOP_ALL_QUERIES
                          else _cost_hint(d.get("category_name") or "", cost, d.get("place_name") or "")),
            "place_url": _kakao_url(d.get("place_url", "")),
            "route_url": _walk_route_url(first, d),
            "phone": _safe_phone(d.get("phone", "")),
            **b,
        }
        if walk_from:
            c["walk_from_anchors"] = walk_from
        if target is not None:
            back = walk_from[1] if walk_from else walk   # 두 장소 사이면 두 번째 장소로, 아니면 기준 장소로 돌아간다
            c["depart_at"] = _floor5(target - timedelta(minutes=back + RETURN_BUFFER_MIN))
        c["hours_check"] = _late_closed(d.get("category_name") or "", now) or (
            d.get("_q") in SHOP_ALL_QUERIES and _is_late(now))   # 매장은 밤늦게 닫았을 가능성이 크다
        c["eligible"] = c["enough_time"] and (not free_only or c["cost_hint"] in FREE_HINTS)
        if menus:
            level = _menu_level(d, menus)
            c["menu_level"] = level
            c["menu_match"] = {2: "가게 이름·분류", 1: "카카오 메뉴 검색", 0: None}[level]
        c["confidence"] = _confidence(c, bool(request_words))
        c["headline"] = None if request_words else _headline(c.get("evidence_counts"), free_only,
                                                                  d.get("category_name") or "")
        c["seasonal_caution"] = _seasonal_caution(c["name"], _season(now))
        if max_walk and walk > max_walk:   # 두 장소 사이 검색은 반경으로 못 거르므로 여기서 한 번 더 확인
            continue
        if c["name"]:
            candidates.append(c)

    if not candidates:
        return {"status": "NO_PLACES", "message": "조건에 맞는 장소를 찾지 못했습니다."}
    prefer_indoor = _season(now) == "겨울" and space_type != "공원"
    candidates.sort(key=lambda c: _rank_key(c, sort, prefer_indoor))
    for i, c in enumerate(candidates, 1):
        c["rank"] = i
    nearest = min(candidates, key=lambda c: c["distance_m"])
    # 에이전트가 받는 결과가 잘리지 않도록: 위 3곳이 모두 조건을 충족하면 3곳만, 아니면 4곳까지 보낸다
    # (12/11 8차: 근거 후기 2건으로 늘린 뒤 결과가 잘려 3위 장소의 신뢰도가 에이전트에 전달되지 않음)
    shown = candidates[:3] if len(candidates) >= 3 and all(c["eligible"] for c in candidates[:3]) else candidates[:4]
    if menus:
        rec = [c for c in shown if c["eligible"]][:3]
        # 사용자 입력은 결과에 되돌려 주지 않는다 (메뉴 이름 대신 '요청한 메뉴'라고 쓴다)
        if rec and not any(c.get("menu_level") for c in rec):
            notes.append("요청한 메뉴로 찾은 가게가 근처에 없어, 메뉴와 관계없이 가까운 식당을 보여 드립니다.")
        elif any(not c.get("menu_level") for c in rec):
            notes.append("요청한 메뉴로 찾은 가게가 적어, 메뉴가 확인되지 않은 식당도 함께 보여 드립니다.")   # 에이전트가 받는 결과가 잘리지 않도록 상위 4곳만 보낸다
    anchor_out = {"name": _safe_label(base.get("place_name", ""), 60)}
    # 같은 이름이 여러 지역에 있을 수 있으므로(예: '중앙도서관') 찾은 기준 장소의 시·도와 시·군·구를 함께 준다
    area = " ".join((first.get("address_name") or first.get("road_address_name") or "").split()[:2])
    if area:
        anchor_out["area"] = _safe_label(area, 30)
    if second is not None:
        anchor_out["between"] = [_safe_label(first.get("place_name", "")), _safe_label(second.get("place_name", ""))]
    return {
        "status": "OK",
        "request_match_order": "moods, purposes 순서",
        "today": now.strftime("%Y-%m-%d"),
        "now": now.strftime("%H:%M"),
        "time_based": target is not None,   # 돌아갈 시각 기준이면 묻는 시각에 따라 결과가 달라진다
        "return_by": target.strftime("%H:%M") if target is not None else None,
        "review_cutoff": cutoff.strftime("%Y-%m-%d"),
        "anchor": anchor_out,
        "season": _season(now),
        "time_cautions": _time_cautions(now, [c["category"] for c in shown]),
        "menu_requested": bool(menus),
        "filters": {"chains_excluded": exclude_chains, "indoor_only": indoor_only,
                    "places_excluded": len(skip_names), "max_walk_min": max_walk},
        "search": {"queries": ["(요청 메뉴)" if q in menu_qs else q for q in queries], "radius_m": radius_used, "sort": sort, "free_only": free_only,
                   "remaining_min": minutes, "walk_basis": "직선거리×1.3 보정, 분당 67m"
                   + (f", 돌아갈 시각 여유 {RETURN_BUFFER_MIN}분" if target is not None else ""),
                   "excluded_unstaffed": excluded},
        "ranking": ("메뉴 요청: 조건 충족 → 메뉴 가게(이름·분류 일치 → 메뉴 검색) → 아래 기준. " if menus else "") + {"취향": "조건 충족 → 신뢰도 → (겨울) 실내 → 요청 단어 후기 수 → 장소명 후기 수 → 거리",
                    "거리": "조건 충족 → 거리", "인기": "조건 충족 → 근거 있음 → 최근 2년 장소명 후기 수 → 거리"}[sort] + " (계절 운영 의심·늦은 시간 운영 확인 필요 공간은 같은 조건에서 뒤로)",
        "recommended": [c["name"] for c in shown if c["eligible"]][:3],
        "note": " ".join(notes) or None,
        "nearest": {"name": nearest["name"], "walk_min": nearest["walk_min"]},
        "candidates": [_compact(c) for c in shown],
    }


@mcp.tool(
    title="기준 장소 근처 머물 공간 찾기",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True),
)
async def find_spaces(
    anchor: Annotated[str, Field(description="기준 장소의 정식 명칭. 예: 국립현대미술관 서울관")],
    space_type: Annotated[str, Field(description="공간 종류: 카페, 서점, 갤러리, 공원, 도서관, 미술관, 박물관, 식사(purposes에 메뉴를 넣으면 그 메뉴로 찾음), 스터디카페, 놀거리(보드게임카페·PC방·만화카페), 소품샵(소품샵·편집숍·그릇·생활소품 등 사지 않고 구경할 수 있는 매장), 기타")] = "카페",
    minutes: Annotated[int | str | None, Field(description="남는 시간(분). 0~600")] = None,
    moods: Annotated[list[str] | str | None, Field(description="원하는 분위기 단어 목록. 예: 조용한, 창가")] = None,
    purposes: Annotated[list[str] | str | None, Field(description="원하는 메뉴나 목적 목록. 예: 말차, 책 읽기")] = None,
    sort: Annotated[str, Field(description="정렬 기준: 취향, 거리, 인기(최근 2년 후기 수)")] = "취향",
    free_only: Annotated[bool | str | None, Field(description="true이면 비용 없이 머물 수 있는 공간(도서관·공원·미술관·박물관 등)을 찾음")] = False,
    anchor2: Annotated[str | None, Field(description="두 번째 기준 장소의 정식 명칭(선택). 있으면 두 장소의 가운데 지점 근처를 찾음")] = None,
    return_by: Annotated[str | None, Field(description="기준 장소로 돌아가야 하는 시각(선택). 'HH:MM' 형식. 예: 16:00. 오전·오후가 불분명하면 4:00처럼 적으면 지금 이후의 가까운 시각으로 계산")] = None,
    exclude_chains: Annotated[bool | str | None, Field(description="true이면 프랜차이즈·지점 매장(체인점)을 후보에서 빼고 개인 가게만 찾음")] = False,
    indoor_only: Annotated[bool | str | None, Field(description="true이면 공원·광장 같은 실외 공간을 빼고 실내만 찾음")] = False,
    exclude_places: Annotated[list[str] | str | None, Field(description="후보에서 뺄 장소 이름 목록(최대 10개). 예: '투썸 말고' → [\"투썸\"], '거기 말고' → 앞 답변의 장소 이름들")] = None,
    max_walk_min: Annotated[int | str | None, Field(description="최대 도보 시간(분, 1~60). 예: '걸어서 10분 이내' → 10")] = None,
) -> dict:
    """기준 장소(또는 두 기준 장소의 가운데 지점) 근처 머물 공간 후보(최대 6곳)와 후보별 최근 2년 이내 블로그 후기를 조회합니다.

    카카오 로컬 키워드 검색과 카카오 블로그 검색만 호출하며, 조회 전용입니다.
    반환값: status, 기준 장소, 검색 조건, 가장 가까운 후보, candidates 목록.
    candidates의 각 항목: 이름, 카테고리, 거리(m), 도보 시간(분), 머물 수 있는 시간(분), 비용 단서,
    카카오맵 링크, 도보 길찾기 링크, 전화번호, 후기 목록(reviews), 조건 충족 여부(eligible), 신뢰도(confidence), 순위(rank),
    늦은 시간 운영 확인 필요(hours_check), return_by가 있으면 출발 시각(depart_at, 5분 단위 내림).
    후보는 서버가 정한 기준(ranking)으로 정렬되며, recommended는 조건을 충족한 상위 3곳의 이름입니다.
    협찬 문구가 있는 글(네이버 블로그는 이미지 배너로만 밝힌 체험단 글 포함)과 2년이 지난 글은 근거에서 제외됩니다.
    후기 원문은 반환하지 않으며, 후기 근거는 서버가 정한 키워드 목록(조용함, 창가·전망 등)의 언급 건수와 후기 링크로만 제공됩니다.
    """
    started = time.perf_counter()
    as_list = lambda v: [v] if isinstance(v, str) else list(v or [])
    moods_l, purposes_l = as_list(moods), as_list(purposes)
    free = free_only is True or str(free_only).strip().lower() in ("true", "1", "yes", "y", "예", "네")
    yes = lambda v: v is True or str(v).strip().lower() in ("true", "1", "yes", "y", "예", "네")
    no_chain, indoor = yes(exclude_chains), yes(indoor_only)
    skip_l = as_list(exclude_places)
    texts = [str(anchor or ""), str(anchor2 or ""), str(return_by or ""), str(space_type or ""), str(sort or ""), str(minutes or ""), str(free_only or ""), str(exclude_chains or ""),
             str(indoor_only or ""), str(max_walk_min or "")] + [str(x) for x in moods_l + purposes_l + skip_l]
    try:
        if any(_suspicious(_clean(t)) for t in texts):
            result = {"status": "INVALID_INPUT", "message": "입력값에 검색 조건이 아닌 문장이 포함되어 검색하지 않았습니다."}
        else:
            result = await run_find_spaces(anchor, space_type, minutes, moods_l, purposes_l, sort, free, anchor2, return_by,
                                           no_chain, indoor, skip_l, max_walk_min)
    except KakaoAuthError:
        result = {"status": "API_ERROR", "message": "장소 검색 서비스(카카오 API) 인증에 실패해 지금은 검색할 수 없습니다."}
    except Exception as e:  # 예상 못 한 오류도 에이전트가 멈추지 않게 상태로 돌려준다
        log.exception("find_spaces failed")
        result = {"status": "ERROR", "message": "일시적인 오류로 검색하지 못했습니다."}
    log.info("find_spaces status=%s candidates=%s free_only=%s %.2fs", result.get("status"),
             len(result.get("candidates", [])), free, time.perf_counter() - started)
    return result


# 입력 형식 오류 메시지가 입력값(공격 문장일 수 있음)을 그대로 인용하지 않도록 감싼다
_original_call_tool = mcp._tool_manager.call_tool


async def _call_tool_without_echo(name, arguments, context=None, convert_result=False):
    try:
        return await _original_call_tool(name, arguments, context=context, convert_result=convert_result)
    except Exception:
        log.warning("tool call rejected: %s (invalid arguments)", name)
        raise ToolError("입력 형식이 올바르지 않아 도구를 실행하지 않았습니다.") from None


mcp._tool_manager.call_tool = _call_tool_without_echo


@mcp.custom_route("/health", methods=["GET"])
async def health(_request):
    from starlette.responses import JSONResponse
    return JSONResponse({"status": "ok"})


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
