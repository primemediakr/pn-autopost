"""프라임뉴스코리아 자동 발행기

정책브리핑(공공데이터포털) 보도자료 -> Gemini로 기사 작성 -> 원문 대조 검증 -> 워드프레스 발행

실행 모드 (환경변수 MODE)
  test : 연결 점검만 (워드프레스 로그인·보도자료 API·Gemini). 아무것도 올리지 않음
  draft: 기사를 만들어 '임시글'로만 올림 (사이트에 안 보임)
  run  : 검증을 통과한 기사는 바로 발행, 걸린 기사는 임시글

필요한 환경변수 (GitHub Secrets)
  WP_URL, WP_USER, WP_APP_PASSWORD, GEMINI_API_KEY, DATA_GO_KR_KEY
"""

import base64
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import requests

KST = timezone(timedelta(hours=9))
UA = "Mozilla/5.0 (compatible; PNAutoPost/1.0; +https://pnews.co.kr)"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state", "published.json")

MODE = os.environ.get("MODE", "test").strip().lower()
MAX_POSTS = int(os.environ.get("MAX_POSTS", "3"))
WP_URL = os.environ.get("WP_URL", "https://pnews.co.kr").rstrip("/")
WP_USER = os.environ.get("WP_USER", "")
WP_PASS = os.environ.get("WP_APP_PASSWORD", "").replace(" ", "")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
DATA_KEY = os.environ.get("DATA_GO_KR_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "").strip()

POLICY_API = "https://apis.data.go.kr/1371000/policyNewsService2/policyNewsList2"

# 테마의 카테고리 슬러그 (AI가 이 중 하나를 고름)
CATEGORIES = {
    "society": "사회 (복지·노동·교육·안전·보건·환경·사건 예방)",
    "politics": "정치 (국무회의·행정·외교·국방·통일·선거)",
    "economy": "경제 (재정·산업·금융·부동산·수출·중소기업·농축산)",
    "world": "국제 (해외 협력·국제기구·해외 동향)",
    "culture": "문화 (문화·예술·관광·체육·언론)",
    "life": "생활 (생활 정보·지원금·제도 변경·소비자)",
    "entertainment": "연예 (방송·영화·음악·한류 콘텐츠)",
    "issue": "이슈 (위 분류에 맞지 않는 화제)",
}

# 이런 말이 들어가면 자동 발행하지 않고 임시글로 둠 (사람 확인 필요)
RISK_WORDS = ["사망", "숨져", "숨진", "사상자", "성폭력", "성범죄", "피의자", "피고인", "구속", "기소",
              "혐의", "자살", "극단적 선택", "참사", "실종"]


def log(*a):
    print(*a, flush=True)


def mask(s):
    """오류 메시지에 키가 새지 않게 가림"""
    for k in (DATA_KEY, GEMINI_KEY, WP_PASS):
        if k:
            s = s.replace(k, "***")
    return s


# ---------------------------------------------------------------- 워드프레스
def wp(method, path, **kw):
    auth = base64.b64encode(f"{WP_USER}:{WP_PASS}".encode()).decode()
    headers = kw.pop("headers", {})
    headers.update({"X-PN-Auth": auth, "User-Agent": UA})  # 가비아가 Authorization 헤더를 막아서 전용 헤더 사용
    # 고유주소 설정과 상관없이 동작하는 ?rest_route= 방식 (/wp-json/ 은 가비아에서 404로 돌려보냄)
    path = path.lstrip("/")
    q = ""
    if "?" in path:
        path, q = path.split("?", 1)
    params = dict(kw.pop("params", {}) or {})
    params["rest_route"] = f"/wp/v2/{path}"
    url = f"{WP_URL}/"
    r = requests.request(method, url, headers=headers, params=params, timeout=60, allow_redirects=False, **kw)
    if r.status_code in (301, 302, 303, 307, 308):
        loc = r.headers.get("Location", "")
        raise RuntimeError(f"워드프레스가 다른 주소로 돌려보냄 ({r.status_code} -> {loc}). "
                           + ("가비아가 해외 접속을 막은 것으로 보입니다." if "gabia" in loc else ""))
    if r.status_code >= 400:
        raise RuntimeError(f"워드프레스 오류 {r.status_code}: {r.text[:300]}")
    return r.json()


def wp_check():
    me = wp("GET", "users/me", params={"context": "edit"})
    log(f"[워드프레스] 로그인 성공: {me.get('name')} (권한: {', '.join(me.get('roles', []))})")


_cat_cache = {}


def cat_id(slug):
    if not _cat_cache:
        for c in wp("GET", "categories", params={"per_page": 100}):
            _cat_cache[c["slug"]] = c["id"]
    return _cat_cache.get(slug) or _cat_cache.get("issue")


def tag_ids(names):
    ids = []
    for n in names[:5]:
        n = n.strip().lstrip("#")
        if not n:
            continue
        found = wp("GET", "tags", params={"search": n, "per_page": 20})
        hit = [t for t in found if t["name"] == n]
        if hit:
            ids.append(hit[0]["id"])
        else:
            try:
                ids.append(wp("POST", "tags", json={"name": n})["id"])
            except RuntimeError as e:
                log("  태그 생성 실패:", n, e)
    return ids


# ---------------------------------------------------------------- 대표 이미지
FONT_BOLD = "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
FONT_REG = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
BAD_IMG = ("logo", "og_", "ogimg", "og-img", "default", "noimg", "no_img", "blank", "icon", "banner", "btn_")


def _abs(url, base):
    if not url:
        return ""
    url = html.unescape(url.strip())
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        m = re.match(r"https?://[^/]+", base or "https://www.korea.kr")
        return (m.group(0) if m else "https://www.korea.kr") + url
    return url if url.startswith("http") else ""


def image_candidates(contents_html, page_url):
    """보도자료 본문 속 사진 -> 원문 페이지 대표사진(og:image) 순서로 후보 목록"""
    cands = []
    for m in re.findall(r'<img[^>]+src=["\']([^"\']+)["\']', contents_html or "", flags=re.I):
        cands.append(_abs(m, page_url))
    if page_url:
        try:
            r = None
            for attempt in range(3):  # 정책브리핑이 가끔 연결을 끊어서 재시도
                try:
                    r = requests.get(page_url, headers={"User-Agent": UA}, timeout=30)
                    break
                except Exception:
                    if attempt == 2:
                        raise
                    time.sleep(5)
            for m in re.findall(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', r.text, flags=re.I):
                cands.append(_abs(m, page_url))
            for m in re.findall(r'<img[^>]+src=["\']([^"\']+)["\']', r.text, flags=re.I):
                u = _abs(m, page_url)
                if "/newsWeb/resources/attaches" in u or "/upload/" in u or "attach" in u.lower():
                    cands.append(u)
        except Exception as e:
            log("  원문 페이지 읽기 실패:", str(e)[:100])
    out = []
    for u in cands:
        if u and u not in out and not any(b in u.lower() for b in BAD_IMG):
            out.append(u)
    return out[:6]


def fetch_photo(url):
    """쓸 만한 사진이면 (바이트, 타입) 반환. 너무 작거나 세로로 긴 이미지·표 이미지는 거름"""
    try:
        from io import BytesIO
        from PIL import Image
        r = requests.get(url, headers={"User-Agent": UA}, timeout=40)
        if r.status_code != 200 or len(r.content) < 15000:
            return None
        im = Image.open(BytesIO(r.content))
        w, h = im.size
        if w < 500 or h < 280 or h > w * 1.3:
            return None
        im = im.convert("RGB")
        if w > 1600:
            im = im.resize((1600, int(h * 1600 / w)))
        buf = BytesIO()
        im.save(buf, "JPEG", quality=88)
        return buf.getvalue()
    except Exception:
        return None


IMG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images")
REPO = os.environ.get("GITHUB_REPOSITORY", "")


def store_image(data):
    """대표 이미지를 이 저장소(공개)의 images 폴더에 올리고, jsDelivr 주소를 돌려줌.
    가비아 서버에는 이미지를 올리지 않음 (서버 보안장치가 이미지 업로드를 막기 때문)"""
    import subprocess
    if not REPO:
        raise RuntimeError("GITHUB_REPOSITORY 없음 (GitHub Actions에서만 동작)")
    now = datetime.now(KST)
    rel = f"images/{now:%Y/%m}/pn-{int(time.time() * 1000)}.jpg"
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    cwd = os.path.dirname(os.path.abspath(__file__))
    run = lambda *a: subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True)
    run("git", "add", rel)
    run("git", "commit", "-q", "-m", f"이미지 {os.path.basename(rel)}")
    for _ in range(3):
        try:
            run("git", "push", "-q")
            break
        except subprocess.CalledProcessError:
            run("git", "pull", "-q", "--rebase")
    else:
        raise RuntimeError("이미지 저장소에 올리기 실패")
    url = f"https://cdn.jsdelivr.net/gh/{REPO}@main/{rel}"
    for _ in range(6):  # CDN에서 열리는지 확인
        try:
            if requests.head(url, timeout=20).status_code == 200:
                break
        except Exception:
            pass
        time.sleep(5)
    return url


def ai_image(title, summary):
    """보도자료 사진이 없을 때 Gemini로 기사 대표 이미지를 생성 (사이트에 'AI 생성 이미지'로 표시됨)"""
    from io import BytesIO
    from PIL import Image
    try:
        r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                         params={"key": GEMINI_KEY, "pageSize": 200}, timeout=60)
        names = [m["name"].split("/")[-1] for m in r.json().get("models", [])
                 if "generateContent" in m.get("supportedGenerationMethods", []) and "image" in m["name"]
                 and "flash" in m["name"]]
    except Exception:
        names = []
    if not names:
        log("  AI 이미지 모델 없음")
        return None
    names.sort(reverse=True)
    prompt = ("뉴스 기사 대표 이미지. 실제 보도사진처럼 자연스러운 사진 스타일, 가로형 16:9.\n"
              f"기사 제목: {title}\n요약: {summary}\n"
              "규칙: 기사 주제를 상징하는 장면이나 사물. 실존 인물·정치인 얼굴 금지, 사람은 뒷모습이나 멀리. "
              "글자·숫자·로고·브랜드·국기 문양 넣지 않기. 과장되거나 자극적인 연출 금지.")
    for model in names[:2]:
        try:
            res = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                params={"key": GEMINI_KEY}, timeout=180,
                                json={"contents": [{"parts": [{"text": prompt}]}],
                                      "generationConfig": {"responseModalities": ["IMAGE", "TEXT"]}})
            if res.status_code != 200:
                log(f"  AI 이미지 실패({model}) {res.status_code}: {mask(res.text)[:150]}")
                continue
            for part in res.json()["candidates"][0]["content"]["parts"]:
                inline = part.get("inlineData") or part.get("inline_data")
                if inline and inline.get("data"):
                    im = Image.open(BytesIO(base64.b64decode(inline["data"]))).convert("RGB")
                    w, h = im.size
                    if h > w * 0.62:  # 가로형으로 자르기
                        nh = int(w * 0.5625); top = (h - nh) // 2
                        im = im.crop((0, top, w, top + nh))
                    if im.size[0] > 1600:
                        im = im.resize((1600, int(im.size[1] * 1600 / im.size[0])))
                    buf = BytesIO(); im.save(buf, "JPEG", quality=88)
                    return buf.getvalue()
        except Exception as e:
            log(f"  AI 이미지 오류({model}):", mask(str(e))[:150])
    return None


def featured_image(title, dept, contents_html, page_url, summary=""):
    """대표 이미지: 보도자료 사진 -> 없으면 AI 생성 이미지(표시) -> 그래도 없으면 None(기사 제외).
    반환: (주소, 사진 설명, AI 여부)"""
    for u in image_candidates(contents_html, page_url):
        data = fetch_photo(u)
        if data:
            try:
                url = store_image(data)
                log("  사진: 보도자료 사진 사용")
                return url, f"사진={dept} 제공(대한민국 정책브리핑)", False
            except Exception as e:
                log("  사진 저장 실패:", mask(str(e))[:150])
    data = ai_image(title, summary)
    if data:
        try:
            url = store_image(data)
            log("  사진: 보도자료 사진이 없어 AI 생성 이미지 사용 (기사에 'AI 생성 이미지' 표시)")
            return url, "AI 생성 이미지", True
        except Exception as e:
            log("  AI 이미지 저장 실패:", mask(str(e))[:150])
    log("  ⚠ 쓸 수 있는 이미지가 없음")
    return None, "", False


def is_card(url):
    """예전에 붙은 텍스트 카드 이미지인지 (1200x750, 위쪽 빨간 띠 + 검은 바탕)"""
    try:
        from io import BytesIO
        from PIL import Image
        im = Image.open(BytesIO(requests.get(url, timeout=30).content)).convert("RGB")
        if im.size != (1200, 750):
            return False
        r, g, b = im.getpixel((600, 4))
        r2, g2, b2 = im.getpixel((600, 300))
        return r > 180 and g < 60 and b < 90 and max(r2, g2, b2) < 40
    except Exception:
        return False


def backfill_images():
    """대표 이미지 없이 올라간 자동 기사에 이미지 채우기"""
    try:
        posts = wp("GET", "posts", params={"per_page": 30, "context": "edit", "status": "publish,draft"})
    except Exception as e:
        log("  (이미지 보충 건너뜀)", mask(str(e))[:120])
        return
    for p in posts:
        raw = p.get("content", {}).get("raw", "")
        cur = (p.get("meta") or {}).get("pn_image_url", "")
        if p.get("featured_media") or "ai-note" not in raw:
            continue
        if cur and not is_card(cur):
            continue
        src = (p.get("meta") or {}).get("pn_source", "")
        m = re.search(r"https?://\S+", src)
        dept = re.sub(r"\s*보도자료.*$", "", src.split("\n")[0]).strip() or "정부"
        title = html.unescape(p.get("title", {}).get("raw", "") or p.get("title", {}).get("rendered", ""))
        log(f"▶ 이미지 보충: {title[:50]}")
        summary = html.unescape(re.sub("<[^>]+>", "", (p.get("excerpt") or {}).get("raw", "")))
        img, cap, is_ai = featured_image(title, dept, "", m.group(0) if m else "", summary)
        if img:
            wp("POST", f"posts/{p['id']}", json={"meta": {"pn_image_url": img, "pn_image_caption": cap,
                                                           "pn_ai_image": "1" if is_ai else ""}})
        elif p.get("status") == "publish":
            wp("POST", f"posts/{p['id']}", json={"status": "draft", "meta": {"pn_image_url": ""}})
            log("  → 이미지를 못 구해 비공개(임시글)로 내림")


# ---------------------------------------------------------------- 보도자료
def get(item, *names):
    low = {k.lower(): v for k, v in item.items()}
    for n in names:
        v = low.get(n.lower())
        if v:
            return v.strip()
    return ""


def fetch_press():
    today = datetime.now(KST)
    params = {"serviceKey": DATA_KEY,
              "startDate": (today - timedelta(days=1)).strftime("%Y%m%d"),
              "endDate": today.strftime("%Y%m%d")}
    r = requests.get(POLICY_API, params=params, headers={"User-Agent": UA}, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(mask(f"보도자료 API 오류 {r.status_code}: {r.text[:300]}"))
    text = r.text.strip()
    if text.startswith("{"):
        raise RuntimeError(mask("보도자료 API가 예상과 다른 응답: " + text[:300]))
    root = ET.fromstring(text)
    code = root.findtext(".//resultCode")
    if code and code not in ("0", "00", "INFO-000"):
        raise RuntimeError(f"보도자료 API 결과 코드 {code}: {root.findtext('.//resultMsg')}")
    items = []
    for el in root.iter():
        kids = list(el)
        if kids and any(k.tag.lower() == "title" for k in kids):
            items.append({k.tag: (k.text or "") for k in kids})
    return items


def is_type1(k):
    k = (k or "").replace(" ", "").lower()
    return k in ("1", "01", "type1", "kogl1", "제1유형", "1유형") or k.endswith("1유형") or k == "y"


def to_text(h):
    h = re.sub(r"(?is)<(script|style).*?</\1>", " ", h or "")
    h = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", h)
    h = re.sub(r"<[^>]+>", " ", h)
    h = html.unescape(h)
    h = re.sub(r"[ \t ]+", " ", h)
    return re.sub(r"\n\s*\n+", "\n", h).strip()


# ---------------------------------------------------------------- Gemini
def pick_model():
    if GEMINI_MODEL:
        return GEMINI_MODEL
    r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                     params={"key": GEMINI_KEY, "pageSize": 200}, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(mask(f"Gemini 모델 목록 오류 {r.status_code}: {r.text[:300]}"))
    names = [m["name"].split("/")[-1] for m in r.json().get("models", [])
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    flash = [n for n in names if "flash" in n and "lite" not in n and "image" not in n
             and "tts" not in n and "live" not in n and "exp" not in n and "preview" not in n]
    if not flash:
        flash = [n for n in names if "flash" in n] or names

    def ver(n):
        m = re.search(r"(\d+(?:\.\d+)?)", n)
        return float(m.group(1)) if m else 0

    flash.sort(key=lambda n: (ver(n), "latest" not in n), reverse=True)
    return flash[0]


PROMPT = """당신은 한국 인터넷신문 '프라임뉴스코리아'의 기자다. 아래 정부 보도자료만 근거로 스트레이트 뉴스 기사를 쓴다.

[절대 규칙]
1. 보도자료에 없는 사실·숫자·날짜·인명·기관명·인용을 절대 만들지 않는다. 추측, 전망, 평가, 의견을 덧붙이지 않는다.
2. 숫자·금액·비율·날짜는 보도자료 표기를 그대로 옮긴다(단위 포함). 계산해서 새 숫자를 만들지 않는다.
3. 첫 문장은 "누가(부처) 무엇을 했다/한다"로 시작하는 리드. 이어서 핵심 내용, 세부 내용, 일정·신청 방법 순서.
4. 문체: 객관적 기사체(~했다, ~밝혔다, ~이다). 홍보 문구·과장 표현 금지. 보도자료 문장을 그대로 베끼지 말고 기사 문장으로 다시 쓴다.
5. 인용은 보도자료에 실제로 있는 발언만, 따옴표 안 문구는 그대로.
6. 제목은 핵심 내용을 담아 40자 이내. 따옴표·느낌표 남발 금지. '단독', '속보' 표기 금지.
7. 본문 4~8문단, 문단당 1~3문장.

[분류] category는 다음 중 하나의 영문 슬러그:
{cats}

[출력] 아래 JSON 하나만 출력:
{{"title": "기사 제목", "summary": "목록에 보일 요약 1~2문장(80자 안팎)", "paragraphs": ["문단1", "문단2", "..."], "category": "슬러그", "tags": ["핵심어1", "핵심어2", "핵심어3"]}}

[보도자료]
부처: {dept}
제목: {title}
부제: {subtitle}
날짜: {date}
본문:
{body}
"""


def write_article(model, src):
    prompt = PROMPT.format(cats="\n".join(f"- {k}: {v}" for k, v in CATEGORIES.items()), **src)
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.3, "responseMimeType": "application/json"}}
    for attempt in range(3):
        r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                          params={"key": GEMINI_KEY}, json=body, timeout=180)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(20 * (attempt + 1))
            continue
        if r.status_code != 200:
            raise RuntimeError(mask(f"Gemini 오류 {r.status_code}: {r.text[:300]}"))
        try:
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
            return json.loads(text)
        except Exception as e:
            raise RuntimeError(f"Gemini 응답을 읽지 못함: {e}")
    raise RuntimeError("Gemini 호출 한도 초과(잠시 후 다시)")


# ---------------------------------------------------------------- 검증
def nums(s):
    out = set()
    for m in re.findall(r"\d[\d,]*(?:\.\d+)?", s):
        n = m.replace(",", "").rstrip(".")
        if len(n) >= 2 or "." in n:  # 한 자리 숫자는 문맥상 흔해서 제외
            out.add(n)
    return out


def verify(art, src_text):
    problems = []
    gen = art.get("title", "") + "\n" + "\n".join(art.get("paragraphs", []))
    src_nums = nums(src_text)
    src_flat = src_text.replace(",", "")
    for n in nums(gen):
        if n not in src_nums and n not in src_flat:
            problems.append(f"원문에 없는 숫자: {n}")
    for w in RISK_WORDS:
        if w in gen:
            problems.append(f"주의 단어: {w}")
    if len(art.get("paragraphs", [])) < 3:
        problems.append("본문이 너무 짧음")
    if not art.get("title") or len(art["title"]) > 60:
        problems.append("제목 길이 이상")
    if art.get("category") not in CATEGORIES:
        problems.append(f"분류 이상: {art.get('category')}")
    return problems


# ---------------------------------------------------------------- 실행
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_state(ids):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(ids[-3000:], f, ensure_ascii=False, indent=0)


def main():
    missing = [k for k, v in {"WP_USER": WP_USER, "WP_APP_PASSWORD": WP_PASS,
                              "GEMINI_API_KEY": GEMINI_KEY, "DATA_GO_KR_KEY": DATA_KEY}.items() if not v]
    if missing:
        log("❌ GitHub Secrets가 비어 있음:", ", ".join(missing))
        sys.exit(1)
    log(f"모드: {MODE} / 한 번에 최대 {MAX_POSTS}건 / {datetime.now(KST):%Y-%m-%d %H:%M} KST")

    ok = True
    try:
        wp_check()
    except Exception as e:
        ok = False
        log("❌ [워드프레스]", mask(str(e)))
    try:
        items = fetch_press()
        groups = {}
        for it in items:
            g = get(it, "GroupingCode") or "(없음)"
            groups[g] = groups.get(g, 0) + 1
        kogl = {}
        for it in items:
            k = get(it, "KoglType") or "(없음)"
            kogl[k] = kogl.get(k, 0) + 1
        log(f"[보도자료] {len(items)}건 받음. 구분별: {groups} / 공공누리 유형별: {kogl}")
        for it in items[:5]:
            log(f"  - [{get(it, 'MinisterCode')}] {get(it, 'Title')[:50]} (유형 {get(it, 'KoglType')}, 본문 {len(to_text(get(it, 'DataContents')))}자)")
    except Exception as e:
        ok = False
        items = []
        log("❌ [보도자료]", mask(str(e)))
    try:
        model = pick_model()
        log(f"[Gemini] 사용할 모델: {model}")
    except Exception as e:
        ok = False
        log("❌ [Gemini]", mask(str(e)))
    if not ok:
        sys.exit(1)
    if MODE == "test":
        log("✅ 연결 점검 완료. 실제 발행은 MODE=draft 또는 run 으로 실행하세요.")
        return

    backfill_images()
    done = load_state()
    # 보도자료(brief)가 있으면 우선, 없으면 공공누리 제1유형(출처표시·변경 허용) 정책뉴스만 사용
    briefs = [it for it in items if get(it, "GroupingCode").lower() == "brief"]
    if not briefs:
        briefs = [it for it in items if is_type1(get(it, "KoglType"))]
    log(f"[선별] 기사화 대상 {len(briefs)}건 (나머지는 이용 조건 확인 불가로 제외)")
    briefs.sort(key=lambda it: get(it, "ApproveDate", "ModifyDate"), reverse=True)
    posted = 0
    for it in briefs:
        if posted >= MAX_POSTS:
            break
        sid = get(it, "NewsItemId", "NewsId", "OriginalUrl") or get(it, "Title")
        if sid in done:
            continue
        body = to_text(get(it, "DataContents", "Contents"))
        if len(body) < 300:  # 본문이 첨부파일에만 있는 경우 등
            log("  건너뜀(본문 짧음):", get(it, "Title")[:50])
            done.append(sid)
            continue
        src = {"dept": get(it, "MinisterCode", "DeptName") or "정부",
               "title": get(it, "Title"),
               "subtitle": " / ".join(x for x in [get(it, "SubTitle1"), get(it, "SubTitle2"), get(it, "SubTitle3")] if x),
               "date": get(it, "ApproveDate", "ModifyDate"),
               "body": body[:7000]}
        log(f"▶ {src['dept']} | {src['title'][:60]}")
        try:
            art = write_article(model, src)
        except Exception as e:
            log("  기사 작성 실패:", mask(str(e)))
            continue
        problems = verify(art, src["title"] + "\n" + src["subtitle"] + "\n" + body)
        status = "publish" if (MODE == "run" and not problems) else "draft"
        if problems:
            log("  ⚠ 검증 걸림 → 임시글:", "; ".join(problems))

        url = get(it, "OriginalUrl")
        source_txt = f"{src['dept']} 보도자료 (대한민국 정책브리핑)" + (f"\n{url}" if url else "")
        paras = "".join(f"<p>{html.escape(p.strip())}</p>" for p in art["paragraphs"] if p.strip())
        paras += ('<p class="ai-note" style="font-size:14px;color:#888">'
                  f"※ 이 기사는 {html.escape(src['dept'])} 보도자료를 바탕으로 AI 도구를 활용해 작성했습니다.</p>")
        img_url, img_cap, img_ai = featured_image(art["title"], src["dept"], get(it, "DataContents", "Contents"),
                                                  url, art.get("summary", ""))
        if not img_url:
            log("  → 이미지가 없어 이 기사는 제외 (올리지 않음)")
            done.append(sid)
            save_state(done)
            continue
        post = {"title": art["title"], "content": paras, "excerpt": art.get("summary", ""),
                "status": status, "categories": [cat_id(art.get("category"))],
                "tags": tag_ids(art.get("tags", [])),
                "meta": {"pn_source": source_txt, "pn_image_url": img_url, "pn_image_caption": img_cap,
                         "pn_ai_image": "1" if img_ai else ""}}
        try:
            res = wp("POST", "posts", json=post)
            log(f"  ✅ {'발행' if status == 'publish' else '임시글'}: {res.get('link')}")
            done.append(sid)
            posted += 1
        except Exception as e:
            log("  ❌ 올리기 실패:", mask(str(e)))
        save_state(done)
        time.sleep(5)
    save_state(done)
    log(f"끝. 이번에 올린 기사 {posted}건")


if __name__ == "__main__":
    main()
