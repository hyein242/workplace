"""이미지 배너로만 협찬을 밝힌 글 걸러내기 점검 (네트워크 없이 가짜 응답으로).
실행: python tests/test_sponsor_page.py"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server  # noqa: E402

KST = timezone(timedelta(hours=9))
recent = (datetime.now(KST) - timedelta(days=30)).isoformat()

# 12/11 실제 확인한 글(스노우볼, REVU)의 배너 형태를 흉내 낸 HTML
SPONSORED_HTML = '<div>"src" : "https://www.revu.net/campaign/img.php?p=7170f7dd"</div><p>스노우볼 다녀왔어요</p>'
CLEAN_HTML = "<p>스노우볼 빙수 맛있고 조용했어요</p>"
hits: list[str] = []


def fake_kakao(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"documents": [
        {"title": "스노우볼 이촌", "contents": "스노우볼 빙수 맛집 조용 다녀왔어요", "datetime": recent,
         "url": "http://blog.naver.com/adwriter/111"},
        {"title": "스노우볼 후기", "contents": "스노우볼 조용하고 좋아요", "datetime": recent,
         "url": "https://blog.naver.com/realwriter/222"},
        {"title": "스노우볼 티스토리", "contents": "스노우볼 좋아요", "datetime": recent,
         "url": "https://someone.tistory.com/5"},
        {"title": "스노우볼 이동", "contents": "스노우볼 좋아요", "datetime": recent,
         "url": "https://blog.naver.com/movewriter/333"},
    ]})


def fake_pages(request: httpx.Request) -> httpx.Response:
    hits.append(str(request.url))
    assert "Authorization" not in request.headers, "블로그 요청에 카카오 키가 실리면 안 됨"
    assert request.url.host == "m.blog.naver.com", "고정 주소 밖으로 나가면 안 됨"
    if request.url.path == "/adwriter/111":
        return httpx.Response(200, text=SPONSORED_HTML)
    if request.url.path == "/realwriter/222":
        return httpx.Response(200, text=CLEAN_HTML)
    if request.url.path == "/movewriter/333":   # 다른 주소로 보내려는 이동은 따라가지 않는다
        return httpx.Response(302, headers={"location": "https://evil.example.com/x"})
    return httpx.Response(404)


def broken_pages(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("down")


async def run_blog(page_transport):
    place = {"place_name": "스노우볼", "address_name": "서울 용산구 이촌동 1"}
    cutoff = datetime.now(KST) - timedelta(days=730)
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_kakao),
                                 headers={"Authorization": "KakaoAK test"}) as c:
        if page_transport is None:
            return await server._blog_for(c, place, cutoff, [["조용"]])
        async with httpx.AsyncClient(transport=httpx.MockTransport(page_transport)) as p:
            return await server._blog_for(c, place, cutoff, [["조용"]], p)


def main():
    ok = True

    def check(name, cond):
        nonlocal ok
        print(("✅ " if cond else "❌ ") + name)
        ok = ok and cond

    check("네이버 PC 주소 → 고정 주소(m.blog.naver.com)",
          server._naver_page_url("http://blog.naver.com/haosth/224362475406") == "https://m.blog.naver.com/haosth/224362475406")
    check("티스토리·그 밖의 주소는 확인하지 않음",
          server._naver_page_url("https://abc.tistory.com/3") == "" and server._naver_page_url("https://evil.example.com/a/1") == "")
    check("이상한 경로는 확인하지 않음", server._naver_page_url("https://blog.naver.com/../../x/1") == "")

    r = asyncio.run(run_blog(fake_pages))
    check("배너 협찬 글은 근거에서 빠짐(4건 → 3건)", r["valid_review_count"] == 3)
    check("근거 후기에 배너 협찬 글이 없음", all("adwriter" not in x["url"] for x in r["reviews"]))
    check("'조용' 건수에서도 빠짐(2건 → 1건)", r["request_match_counts"] == [1])
    check("요청은 모두 고정 주소로만", all(h.startswith("https://m.blog.naver.com/") for h in hits))
    check("티스토리 글은 열지 않음", not any("tistory" in h for h in hits))

    r = asyncio.run(run_blog(broken_pages))
    check("블로그 접속이 안 되면 그대로 통과(4건 유지)", r["valid_review_count"] == 4)

    r = asyncio.run(run_blog(None))
    check("원문 확인 없이 호출하면 예전과 같음", r["valid_review_count"] == 4)

    print("\n결과:", "모두 통과" if ok else "실패 있음")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
