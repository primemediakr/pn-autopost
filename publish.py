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
from email.utils import parsedate_to_datetime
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
KOBIS_KEY = os.environ.get("KOBIS_KEY", "")
KOPIS_KEY = os.environ.get("KOPIS_KEY", "")
PEXELS_KEY = os.environ.get("PEXELS_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "").strip()

POLICY_API = "https://apis.data.go.kr/1371000/policyNewsService2/policyNewsList2"

# 테마의 카테고리 슬러그 (AI가 이 중 하나를 고름)
CATEGORIES = {
    "society": "사회 (복지·노동·교육·안전·보건·환경·사건 예방)",
    "politics": "정치 (국무회의·행정·외교·국방·통일·선거)",
    "economy": "경제 (재정·산업 정책·금융·증시·부동산·수출·기업 실적·투자·중소기업·농축산)",
    "world": "국제 (해외 협력·국제기구·해외 동향)",
    "culture": "문화 (문화·예술·관광·종교·언론·체육 정책)",
    "life": "생활 (날씨·교통·생활 정보·지원금·제도 변경·소비자·건강·신제품 출시와 공개(자동차·휴대폰·가전·식품 등))",
    "entertainment": "연예 (방송·영화·음악·연예인·한류 콘텐츠)",
    "sports": "스포츠 (축구·야구·농구·배구·골프·e스포츠·올림픽 등 경기·선수·구단 소식)",
    "issue": "이슈 (사건·사고·재난 등 실시간 화제, 그리고 위 어느 분류에도 맞지 않는 화제)",
}

# 이런 말이 들어가면 자동 발행하지 않고 임시글로 둠 (사람 확인 필요)
RISK_WORDS = ["사망", "숨져", "숨진", "사상자", "성폭력", "성범죄", "피의자", "피고인", "구속", "기소",
              "혐의", "자살", "극단적 선택", "참사", "실종"]


_LOG_LINES = []


def log(*a):
    line = " ".join(str(x) for x in a)
    print(line, flush=True)
    _LOG_LINES.append(line)


def save_run_log():
    """실행 기록을 저장소 state/logs/날짜.txt 에 남김 (Claude가 직접 확인용, 7일 보관)"""
    try:
        d = os.path.join(os.path.dirname(STATE_FILE), "logs")
        os.makedirs(d, exist_ok=True)
        now = datetime.now(timezone(timedelta(hours=9)))
        with open(os.path.join(d, now.strftime("%Y-%m-%d") + ".txt"), "a", encoding="utf-8") as f:
            f.write(f"\n===== {now:%H:%M} 실행 =====\n" + mask("\n".join(_LOG_LINES)) + "\n")
        for name in sorted(os.listdir(d))[:-7]:
            os.remove(os.path.join(d, name))
    except Exception as e:
        print("실행 기록 저장 실패:", e)


def mask(s):
    """오류 메시지에 키가 새지 않게 가림"""
    for k in (DATA_KEY, GEMINI_KEY, WP_PASS, os.environ.get("KOBIS_KEY", ""), os.environ.get("KOPIS_KEY", ""),
              os.environ.get("PEXELS_KEY", "")):
        if k:
            s = s.replace(k, "***")
    if WP_USER:
        s = re.sub(r"(로그인 성공: )" + re.escape(WP_USER), r"\1***", s)   # 공개 기록에 관리자 아이디 노출 방지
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
    # 가비아 서버가 가끔 늦게 응답 → 조회(GET)는 최대 3번 재시도, 쓰기(POST)는 넉넉히 기다림(중복 발행 방지 위해 재시도 안 함)
    tries = 3 if method == "GET" else 1
    for attempt in range(tries):
        try:
            r = requests.request(method, url, headers=headers, params=params,
                                 timeout=(20, 60 if method == "GET" else 150), allow_redirects=False, **kw)
            break
        except (requests.Timeout, requests.ConnectionError):
            if attempt == tries - 1:
                raise
            time.sleep(10 * (attempt + 1))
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
    try:
        return _tag_ids(names)
    except Exception as e:
        log("  태그 처리 실패(태그 없이 발행):", mask(str(e))[:120])
        return []


def _tag_ids(names):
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


def fetch_photo(url, allow_vertical=False):
    """쓸 만한 사진이면 (바이트, 타입) 반환. 너무 작거나 세로로 긴 이미지·표 이미지는 거름"""
    try:
        from io import BytesIO
        from PIL import Image
        r = requests.get(url, headers={"User-Agent": UA}, timeout=40)
        if r.status_code != 200 or len(r.content) < 15000:
            return None
        im = Image.open(BytesIO(r.content))
        w, h = im.size
        im = im.convert("RGB")
        if allow_vertical and h > w * 1.1 and w >= 250:
            # 세로 포스터: 흐린 배경 위에 포스터를 가운데 얹어 가로형(16:10)으로
            from PIL import ImageFilter
            W, H = 1200, 750
            bg = im.resize((W, int(h * W / w))).crop((0, 0, W, H)).filter(ImageFilter.GaussianBlur(30))
            ph = H - 60
            pw = int(w * ph / h)
            bg.paste(im.resize((pw, ph)), ((W - pw) // 2, 30))
            im, w, h = bg, W, H
        if w < 500 or h < 280 or h > w * 1.3:
            return None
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
            # 실행 중 바뀐 기록 파일(state/)이 있어도 받아올 수 있게 autostash (없으면 "unstaged changes"로 실패)
            run("git", "pull", "-q", "--rebase", "--autostash")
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


AI_IMAGE_OFF = [False]


WIKI_UA = {"User-Agent": "PrimeNewsKorea/1.0 (https://pnews.co.kr; news photo lookup)"}
FREE_LICENSES = ("cc0", "public domain", "pd", "cc by", "cc-by", "cc by-sa", "cc-by-sa")
ROLE_WORDS = {
    "가수": ("가수", "singer", "아이돌", "래퍼", "rapper", "보컬", "musician", "음악가", "싱어송라이터"),
    "아이돌": ("가수", "singer", "아이돌", "idol", "래퍼", "그룹"),
    "배우": ("배우", "actor", "actress", "탤런트"),
    "방송인": ("방송인", "television personality", "presenter", "mc", "아나운서", "코미디언", "개그맨", "comedian"),
    "코미디언": ("코미디언", "개그맨", "개그우먼", "comedian", "방송인"),
    "운동선수": ("선수", "player", "athlete", "footballer", "baseball", "축구", "야구", "농구", "배구", "골프"),
}


def _wd_claim_ids(ent, prop):
    out = []
    for c in ent.get("claims", {}).get(prop, []):
        v = c.get("mainsnak", {}).get("datavalue", {}).get("value")
        if isinstance(v, dict) and "id" in v:
            out.append(v["id"])
        elif isinstance(v, str):
            out.append(v)
    return out


def _norm_k(t):
    return re.sub(r"[\s·\-_.,()'\"]", "", (t or "")).lower()


def person_photo(name, role, context=None):
    """연예인·선수 본인 사진: 위키데이터에 '그 인물의 대표 사진'으로 등록된 자유 이용 사진만 사용.
    다른 사람 사진이 붙는 사고를 막기 위해 아래를 '모두' 만족해야만 씀:
      1) 같은 이름(라벨·별칭, 한국어·영어)의 사람이 위키데이터 검색 결과에 '딱 1명'만 있을 것
         (예: '리사'처럼 같은 이름이 2명 이상이면 국적·직업과 상관없이 쓰지 않음)
      2) 기사 속 소속 그룹·팀·소속사·대표작 중 하나가 그 인물 정보(설명·소속 그룹·소속팀·소속사)에 들어 있을 것
      3) 직업이 기사와 맞을 것, 대표 사진(P18)이 있고 CC0·퍼블릭도메인·CC BY·CC BY-SA일 것
    반환: (이미지 데이터, 사진 설명) 또는 (None, '')"""
    name = (name or "").strip()
    ctx = [_norm_k(c) for c in (context or []) if isinstance(c, str) and len(_norm_k(c)) >= 2]
    if not name or len(name) < 2:
        return None, ""
    if not ctx:
        log(f"  인물 사진: '{name}' 소속·대표작 정보가 없어 쓰지 않음")
        return None, ""
    words = ROLE_WORDS.get((role or "").strip(), ())
    try:
        ids = []
        for lang in ("ko", "en"):
            r = requests.get("https://www.wikidata.org/w/api.php", headers=WIKI_UA, timeout=20, params={
                "action": "wbsearchentities", "search": name, "language": lang, "uselang": lang,
                "type": "item", "limit": 15, "format": "json"})
            ids += [c["id"] for c in r.json().get("search", []) if c["id"] not in ids]
        if not ids:
            return None, ""
        ents = {}
        for k in range(0, len(ids), 40):
            r = requests.get("https://www.wikidata.org/w/api.php", headers=WIKI_UA, timeout=20, params={
                "action": "wbgetentities", "ids": "|".join(ids[k:k + 40]), "languages": "ko|en",
                "props": "labels|aliases|descriptions|claims", "format": "json"})
            ents.update(r.json().get("entities", {}))
    except Exception as e:
        log("  인물 사진 검색 오류:", str(e)[:120])
        return None, ""
    same = []
    for qid, e in ents.items():
        if "Q5" not in _wd_claim_ids(e, "P31"):
            continue
        names = set()
        for lang in ("ko", "en"):
            names.add(e.get("labels", {}).get(lang, {}).get("value", ""))
            names |= {a.get("value", "") for a in e.get("aliases", {}).get(lang, [])}
        if _norm_k(name) in {_norm_k(n) for n in names if n}:
            same.append((qid, e))
    if len(same) != 1:
        if len(same) > 1:
            log(f"  인물 사진: '{name}' 이름이 같은 사람이 {len(same)}명이라 쓰지 않음 (동명이인 방지)")
        return None, ""
    qid, e = same[0]
    desc = " ".join(d.get("value", "") for d in e.get("descriptions", {}).values())
    if words and not any(w in desc.lower() for w in words):
        log(f"  인물 사진: '{name}' 직업이 기사와 달라 쓰지 않음")
        return None, ""
    imgs = _wd_claim_ids(e, "P18")
    if not imgs:
        return None, ""
    # 소속 그룹(P463)·소속팀(P54)·소속사(P264)·대표작(P800)·소속(P1416) 이름까지 모아서 기사 정보와 대조
    rel = []
    for p in ("P463", "P54", "P264", "P800", "P1416", "P361"):
        rel += _wd_claim_ids(e, p)
    rel_text = desc
    if rel:
        try:
            r = requests.get("https://www.wikidata.org/w/api.php", headers=WIKI_UA, timeout=20, params={
                "action": "wbgetentities", "ids": "|".join(rel[:40]), "languages": "ko|en",
                "props": "labels|aliases", "format": "json"})
            for re_ in r.json().get("entities", {}).values():
                for lang in ("ko", "en"):
                    rel_text += " " + re_.get("labels", {}).get(lang, {}).get("value", "")
                    rel_text += " " + " ".join(a.get("value", "") for a in re_.get("aliases", {}).get(lang, []))
        except Exception:
            pass
    rt = _norm_k(rel_text)
    if not any(c in rt for c in ctx):
        log(f"  인물 사진: '{name}' 위키데이터 정보와 기사 속 소속({', '.join(context or [])})이 맞지 않아 쓰지 않음")
        return None, ""
    fname = imgs[0]
    try:
        r = requests.get("https://commons.wikimedia.org/w/api.php", headers=WIKI_UA, timeout=20, params={
            "action": "query", "titles": "File:" + fname, "prop": "imageinfo",
            "iiprop": "url|extmetadata", "iiurlwidth": 1400, "format": "json"})
        page = next(iter(r.json()["query"]["pages"].values()))
        info = page["imageinfo"][0]
        meta = info.get("extmetadata", {})
        lic = re.sub(r"<[^>]+>", "", meta.get("LicenseShortName", {}).get("value", "")).strip()
        artist = re.sub(r"<[^>]+>", "", meta.get("Artist", {}).get("value", "")).strip()[:40]
        if not lic.lower().startswith(FREE_LICENSES):
            log(f"  인물 사진: 이용 조건({lic})이 자유 이용이 아니라 쓰지 않음")
            return None, ""
        data = fetch_photo(info.get("thumburl") or info["url"], allow_vertical=True)
        if not data:
            return None, ""
        log(f"  사진: 위키미디어 공용 인물 사진 ({name}, {qid}, {lic})")
        return data, f"{name} 사진=위키미디어 공용({artist + ', ' if artist else ''}{lic})"
    except Exception as e:
        log("  인물 사진 가져오기 오류:", str(e)[:120])
        return None, ""


MODEL_REF = [None]   # 이번 실행에서 쓰는 Gemini 모델 (사진 검사용)

PHOTO_CHECK = """너는 신문사 사진 데스크다. 아래 기사 제목에 이 자료사진을 '대표 사진'으로 붙여도 되는지 판단한다.
기사 제목: {title}

다음 중 하나라도 해당하면 안 된다(ok=false):
1. 자동차·휴대폰·가전·의류·음료 등 특정 회사의 제품으로 알아볼 수 있는 물건이 크게 보임 (로고·엠블럼·특징적인 앞모양·디자인으로 브랜드를 알 수 있음). 기사 속 제품·회사와 다른 브랜드면 독자가 착각하므로 절대 안 됨
2. 회사·브랜드 로고, 간판, 상표가 읽힐 정도로 보임
3. 얼굴을 알아볼 수 있는 사람이 사진의 주인공처럼 크게 나옴 (기사 속 인물로 오해할 수 있음)
4. 다른 나라임이 분명한 장소·국기·글자가 기사 내용과 맞지 않게 보임
5. 사진 속 글자가 많거나, 기사 분위기와 크게 어긋남 (사고 기사에 웃는 장면 등)

일반적인 풍경·건물·도로 원경·사물·손·뒷모습처럼 특정 회사나 인물로 오해할 여지가 없으면 ok=true.
JSON 하나만: {{"ok": true 또는 false, "reason": "한 줄"}}"""


def photo_ok(data, title):
    """자료사진이 기사에 붙어도 되는지 Gemini가 사진을 보고 판단 (확인 못 하면 안 씀)"""
    if not MODEL_REF[0]:
        return False, "검사 모델 없음"
    try:
        res = gemini_json(MODEL_REF[0], {"contents": [{"parts": [
            {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(data).decode()}},
            {"text": PHOTO_CHECK.format(title=title)}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}})
        return bool(res.get("ok")), str(res.get("reason", ""))[:80]
    except Exception as e:
        return False, "검사 실패: " + mask(str(e))[:60]


def stock_image(query, title=""):
    """무료 자료사진(Pexels, 상업적 이용 가능). 사진마다 Gemini가 '오해 소지(다른 브랜드 제품·로고·인물 얼굴)'를 검사.
    반환: (이미지 데이터, 사진 설명) 또는 (None, '')"""
    if not PEXELS_KEY or not query:
        return None, ""
    try:
        r = requests.get("https://api.pexels.com/v1/search", headers={"Authorization": PEXELS_KEY},
                         params={"query": query, "orientation": "landscape", "per_page": 10, "size": "large"}, timeout=30)
        if r.status_code != 200:
            log(f"  자료사진 검색 실패 {r.status_code}")
            return None, ""
        photos = r.json().get("photos", [])
    except Exception as e:
        log("  자료사진 검색 오류:", str(e)[:120])
        return None, ""
    used = set(load_state_images())
    tried = 0
    for p in photos:
        if str(p.get("id")) in used:      # 같은 사진 반복 사용 방지
            continue
        if tried >= 4:
            break
        data = fetch_photo(p["src"].get("large2x") or p["src"]["large"])
        if not data:
            continue
        tried += 1
        ok, why = photo_ok(data, title or query)
        if not ok:
            log(f"  자료사진 탈락: {why}")
            continue
        remember_image(str(p["id"]))
        return data, f"자료사진=Pexels({p.get('photographer', '')})"
    return None, ""


IMG_STATE = os.path.join(os.path.dirname(STATE_FILE), "used_images.json")


def load_state_images():
    try:
        return json.load(open(IMG_STATE, encoding="utf-8"))
    except Exception:
        return []


def remember_image(pid):
    ids = load_state_images()[-3000:] + [pid]
    json.dump(ids, open(IMG_STATE, "w", encoding="utf-8"))


def place_photo(name, en, title):
    """기사의 중심이 기관·건물·장소일 때 위키미디어 공용의 자유 이용 사진을 찾는다(예: 대법원 청사, 국회의사당).
    조건: 파일 제목이나 설명에 그 이름이 있고, 가로형·충분한 크기·자유 이용 조건이며, 사진 검사를 통과할 것."""
    name, en = (name or "").strip(), (en or "").strip()
    if len(name) < 2:
        return None, ""
    keys = [_norm_k(x) for x in (name, en) if x]
    used = set(load_state_images())
    cands = []
    for q in [x for x in (name, en) if x]:
        try:
            r = requests.get("https://commons.wikimedia.org/w/api.php", headers=WIKI_UA, timeout=20, params={
                "action": "query", "generator": "search", "gsrsearch": q + " filetype:bitmap", "gsrnamespace": 6,
                "gsrlimit": 10, "prop": "imageinfo", "iiprop": "url|extmetadata|size|mime", "iiurlwidth": 1600,
                "format": "json"})
            pages = sorted(r.json().get("query", {}).get("pages", {}).values(), key=lambda x: x.get("index", 99))
        except Exception as e:
            log("  장소 사진 검색 오류:", str(e)[:100])
            continue
        for pg in pages:
            info = (pg.get("imageinfo") or [{}])[0]
            meta = info.get("extmetadata", {})
            lic = re.sub(r"<[^>]+>", "", meta.get("LicenseShortName", {}).get("value", "")).strip()
            desc = re.sub(r"<[^>]+>", "", meta.get("ImageDescription", {}).get("value", ""))
            text = _norm_k(pg.get("title", "") + " " + desc)
            if info.get("mime") not in ("image/jpeg", "image/png") or info.get("width", 0) < 1000 \
                    or info.get("width", 0) < info.get("height", 1) * 1.15:
                continue
            if not lic.lower().startswith(FREE_LICENSES) or not any(k and k in text for k in keys):
                continue
            artist = re.sub(r"<[^>]+>", "", meta.get("Artist", {}).get("value", "")).strip()[:40]
            cands.append((f"commons:{pg.get('pageid')}", info.get("thumburl") or info.get("url"), lic, artist))
    cands = list(dict.fromkeys(cands))
    cands.sort(key=lambda c: c[0] in used)          # 아직 안 쓴 사진 먼저 (다 썼으면 다시 씀)
    for pid, url, lic, artist in cands[:4]:
        data = fetch_photo(url)
        if not data:
            continue
        ok, why = photo_ok(data, f"{title} (사진 대상: {name} 건물·전경)")
        if not ok:
            log(f"  장소 사진 탈락: {why}")
            continue
        if pid not in used:
            remember_image(pid)
        log(f"  사진: 위키미디어 공용 장소 사진 ({name}, {lic})")
        return data, f"{name} 자료사진=위키미디어 공용({artist + ', ' if artist else ''}{lic})"
    return None, ""


def ai_image(title, summary, hint=""):
    """보도자료 사진이 없을 때 Gemini로 기사 대표 이미지를 생성 (사이트에 'AI 생성 이미지'로 표시됨)"""
    from io import BytesIO
    from PIL import Image
    if AI_IMAGE_OFF[0]:
        return None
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
    prompt = ("한국 언론사의 기사 대표 사진처럼 보이는 사실적인 사진. 가로형 16:9, 자연광, 과하지 않은 색감, 일반 보도사진 구도.\n"
              f"기사 제목: {title}\n요약: {summary}\n"
              + (f"장면 참고(이 중 기사에 가장 맞는 것 하나): {hint}\n" if hint else "")
              + "장면 고르는 법: 이런 기사에 언론이 흔히 쓰는 자료 장면을 고른다 — 재판·수사는 법원·청사 건물 외관이나 법정 집기, "
              "정치·정책은 회의장·연단·서류, 경제는 거래소 전광판 분위기·공장·항만·매장 내부, 사건·사고는 현장 원경(구급차·경찰차·통제선), "
              "스포츠는 경기장 전경·공·장비, 연예는 무대 조명·마이크·객석. 배경은 한국의 도시·건물 분위기로.\n"
              "규칙: 실존 인물·정치인·연예인의 얼굴 금지, 사람은 뒷모습이나 멀리 작게. 읽히는 글자·숫자·간판·로고·브랜드·국기 문양 넣지 않기. "
              "피·부상·시신·범행 장면 등 자극적인 연출 금지. 그림·일러스트·합성 느낌 금지.")
    for model in names[:2]:
        try:
            res = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                params={"key": GEMINI_KEY}, timeout=180,
                                json={"contents": [{"parts": [{"text": prompt}]}],
                                      "generationConfig": {"responseModalities": ["IMAGE", "TEXT"]}})
            if res.status_code == 429:
                log("  AI 이미지: 무료 등급에서는 사용 불가(한도 0) → 이번 실행에서 AI 이미지 시도 안 함")
                AI_IMAGE_OFF[0] = True
                return None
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


def featured_image(title, dept, contents_html, page_url, summary="", allow_vertical=False, query="", person=None, place=None):
    """대표 이미지: 보도자료 사진 -> 없으면 AI 생성 이미지(표시) -> 그래도 없으면 None(기사 제외).
    반환: (주소, 사진 설명, AI 여부)"""
    for u in image_candidates(contents_html, page_url):
        data = fetch_photo(u, allow_vertical)
        if data:
            try:
                url = store_image(data)
                log("  사진: 원문 사진 사용")
                return url, f"사진={dept} 제공(대한민국 정책브리핑)", False
            except Exception as e:
                log("  사진 저장 실패:", mask(str(e))[:150])
    if person and person.get("name"):
        data, cap = person_photo(person.get("name"), person.get("role"), person.get("context"))
        if data:
            try:
                return store_image(data), cap, False
            except Exception as e:
                log("  인물 사진 저장 실패:", mask(str(e))[:150])
    if place and place.get("name"):
        data, cap = place_photo(place.get("name"), place.get("en"), title)
        if data:
            try:
                return store_image(data), cap, False
            except Exception as e:
                log("  장소 사진 저장 실패:", mask(str(e))[:150])
    queries = [x.strip() for x in (query or "").split("|") if x.strip()][:3]
    for qx in queries:
        data, cap = stock_image(qx, title)
        if data:
            try:
                url = store_image(data)
                log(f"  사진: 원문 사진이 없어 자료사진 사용 ({qx})")
                return url, cap, False
            except Exception as e:
                log("  자료사진 저장 실패:", mask(str(e))[:150])
    data = ai_image(title, summary, " / ".join(queries))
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


def fetch_press(api=None):
    today = datetime.now(KST)
    params = {"serviceKey": DATA_KEY,
              "startDate": (today - timedelta(days=1)).strftime("%Y%m%d"),
              "endDate": today.strftime("%Y%m%d")}
    r = http_get(api or POLICY_API, params=params, timeout=60)   # 직접 접속 실패 시 국내 서버 경유
    if r.status_code != 200:
        raise RuntimeError(mask(f"보도자료 API 오류 {r.status_code}: {r.text[:300]}"))
    text = r.text.strip()
    if text.startswith("{"):
        raise RuntimeError(mask("보도자료 API가 예상과 다른 응답: " + text[:300]))
    m_auth = re.search(r"<returnAuthMsg>([^<]+)</returnAuthMsg>", text)
    if m_auth:   # 인증키 미등록·활용신청 안 됨 등 (공공데이터포털 공통 오류 응답)
        raise RuntimeError("보도자료 API 인증 오류: " + m_auth.group(1))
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
FALLBACK_MODELS = []


GEMINI_FAILS = [0]
DEAD_MODELS = set()      # 이번 실행에서 응답 없던 모델은 다시 안 부름
GOOD_MODEL = [None]      # 이번 실행에서 응답한 모델을 먼저 씀


def gemini_json(model, body):
    """Gemini 호출: 빠르게 포기하고 다음 모델로. 생각(thinking)은 최소로 해서 응답 속도 확보"""
    if GEMINI_FAILS[0] >= 2:
        raise RuntimeError("Gemini가 계속 응답하지 않아 이번 실행은 여기서 멈춤 (다음 실행 때 다시)")
    last = ""
    order = [x for x in dict.fromkeys([GOOD_MODEL[0], model] + FALLBACK_MODELS[:3]) if x and x not in DEAD_MODELS]
    for m in order:
        b = json.loads(json.dumps(body))
        b.setdefault("generationConfig", {})["thinkingConfig"] = {"thinkingBudget": 0} if "2." in m else {"thinkingLevel": "low"}
        for attempt in range(2):
            try:
                r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                                  params={"key": GEMINI_KEY}, json=b, timeout=(15, 75))
            except requests.RequestException as e:
                last = f"{m}: 응답 지연 ({type(e).__name__})"
                time.sleep(5)
                continue
            if r.status_code == 400 and "thinking" in r.text.lower():
                b["generationConfig"].pop("thinkingConfig", None)   # 이 모델이 설정을 모르면 빼고 다시
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last = f"{m}: {r.status_code}"
                time.sleep(15 * (attempt + 1))
                continue
            if r.status_code != 200:
                raise RuntimeError(mask(f"Gemini 오류 {r.status_code}: {r.text[:300]}"))
            try:
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
                if m != model and GOOD_MODEL[0] != m:
                    log(f"  (예비 모델 {m} 사용, 이번 실행은 계속 이 모델로)")
                GOOD_MODEL[0] = m
                GEMINI_FAILS[0] = 0
                return json.loads(text)
            except Exception as e:
                raise RuntimeError(f"Gemini 응답을 읽지 못함: {e}")
        if "응답 지연" in last and last.startswith(m):
            DEAD_MODELS.add(m)
        log(f"  [Gemini] {m} 응답 없음 → 다음 모델 시도")
    GEMINI_FAILS[0] += 1
    raise RuntimeError(f"Gemini 호출 실패 ({last})")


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
    FALLBACK_MODELS[:] = flash[1:4]
    return flash[0]


PROMPT = """당신은 한국 인터넷신문 '프라임뉴스코리아'의 기자다. 아래 정부 보도자료만 근거로 스트레이트 뉴스 기사를 쓴다.

[절대 규칙]
1. 보도자료에 없는 사실·숫자·날짜·인명·기관명·인용을 절대 만들지 않는다. 추측, 전망, 평가, 의견을 덧붙이지 않는다.
2. 숫자·금액·비율·날짜는 보도자료 표기를 그대로 옮긴다(단위 포함). 계산해서 새 숫자를 만들지 않는다.
3. 첫 문장은 "누가(부처) 무엇을 했다/한다"로 시작하는 리드. 이어서 핵심 내용, 세부 내용, 일정·신청 방법 순서.
4. 문체: 객관적 기사체(~했다, ~밝혔다, ~이다). 홍보 문구·과장 표현 금지. 보도자료 문장을 그대로 베끼지 말고 기사 문장으로 다시 쓴다.
5. 인용은 보도자료에 실제로 있는 발언만, 따옴표 안 문구는 그대로.
6. 제목은 검색에 잘 걸리게 쓴다: 사람들이 검색창에 칠 핵심어(인물·기관·회사·제품·지역·제도 이름)를 제목 맨 앞에 두고, 무엇이 어떻게 됐는지(숫자·금액·대상·날짜·결과)를 구체적으로 담는다. 22~38자. 신청 방법·대상·금액·일정처럼 독자가 바로 궁금해할 정보가 있으면 제목에 넣는다. '관련 소식', '~에 대해' 같은 막연한 표현, '충격·경악·결국·이것' 같은 낚시 표현, 물음표 제목, 따옴표·느낌표 남발 금지. '단독', '속보' 표기 금지.
7. 본문 4~8문단, 문단당 1~3문장.

[분류] category는 다음 중 하나의 영문 슬러그:
{cats}

[출력] 아래 JSON 하나만 출력:
{{"title": "기사 제목", "summary": "목록에 보일 요약 1~2문장(80자 안팎)", "paragraphs": ["문단1", "문단2", "..."], "category": "슬러그", "tags": ["사람들이 실제로 검색할 핵심어 3~5개"], "image_query": "자료사진 검색어(영어 2~4단어, 기사 주제를 나타내는 일반적인 장면·사물. 사람 이름·회사명·브랜드 금지. 예: korean palace tourists, airplane runway, stock market screen. 특정 회사 제품 기사(자동차·휴대폰 등)는 그 제품 대신 배경 장면으로: 예 자동차 신차 기사 → car showroom interior blur, city road traffic night)"}}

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
    return gemini_json(model, body)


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


def revive_git_failed(done):
    """사진 올리기(git) 오류 때문에 '이미지가 없어 제외'로 빠진 오늘의 화제는 한 번만 다시 시도하게 되살림.
    (기사 자체의 문제가 아니라 저장소 사정으로 빠진 것이므로)"""
    base = os.path.dirname(STATE_FILE)
    today = datetime.now(KST)
    try:
        text = open(os.path.join(base, "logs", today.strftime("%Y-%m-%d") + ".txt"), encoding="utf-8").read()
    except Exception:
        return done
    mark = os.path.join(base, "revived.json")
    try:
        revived = json.load(open(mark, encoding="utf-8"))
    except Exception:
        revived = []
    n = 0
    for block in re.split(r"\n(?=▶ )", text):
        m = re.match(r"▶ \(trend\) .* \| (.+)", block)
        if not m or "저장 실패: Command" not in block or "이미지가 없어 제외" not in block:
            continue
        sid = f"trend:{today:%Y%m%d}:{m.group(1).strip()}"
        if sid in done and sid not in revived:
            done.remove(sid)
            revived.append(sid)
            n += 1
    if n:
        with open(mark, "w", encoding="utf-8") as f:
            json.dump(revived[-200:], f, ensure_ascii=False)
        save_state(done)
        log(f"[발행 관리] 사진 저장 오류로 빠졌던 화제 {n}건을 다시 시도 대상으로 되돌림")
    return done


def save_state(ids):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(ids[-3000:], f, ensure_ascii=False, indent=0)



# ================================================================ 여러 출처 수집기
# 각 수집기는 아래 형태의 dict 목록을 돌려준다
#   sid: 중복 방지용 고유값, kind: press|trend|data, dept: 출처 기관/언론,
#   title, body(원문 텍스트), url(원문 주소), html(사진 찾기용 원문 HTML), credit(출처 표시 문구),
#   photo_caption(실사진일 때 설명), hint(카테고리 힌트), limit_key(출처별 1회 상한 묶음)

# 자동 발행에서 다루지 않는 주제: 자살·자해, 아동·청소년이 피해자인 사건(피해 아동 신원 보도는 법으로 금지), 성착취물
# (성인 대상 성범죄 사건은 법원·수사기관이 밝힌 사실만 익명으로 쓰는 조건으로 2026-12-22부터 허용)
HARD_EXCLUDE = ["자살", "극단적 선택", "극단 선택", "스스로 목숨", "투신", "성착취", "아동학대", "미성년", "초등학생", "중학생",
                "고등학생", "학폭", "학교폭력"]

PER_RUN = {"policy": 2, "ministry": 2, "mofa": 1, "weather": 1, "trend": 2, "movie": 1, "stage": 1}


RELAY_HOSTS = ("apis.data.go.kr", "kobis.or.kr", "kopis.or.kr")   # 해외에서 접속이 자주 끊기는 국내 공공 API
RELAY_STATE = {"direct_down": set(), "relay_down": False}


class _Relayed:
    """국내 서버(워드프레스)를 거쳐 받은 응답. requests 응답처럼 쓸 수 있게 필요한 것만 흉내"""
    def __init__(self, status, raw):
        self.status_code, self.content = status, raw
        self.encoding = self.apparent_encoding = "utf-8"

    @property
    def text(self):
        return self.content.decode(self.encoding or "utf-8", "replace")

    def json(self):
        return json.loads(self.text)


def relay_get(url, params=None):
    """직접 접속이 안 될 때 우리 워드프레스 서버(국내)를 거쳐 받기"""
    full = requests.Request("GET", url, params=params).prepare().url
    auth = base64.b64encode(f"{WP_USER}:{WP_PASS}".encode()).decode()
    r = requests.post(f"{WP_URL}/", params={"rest_route": "/pn/v1/relay"}, json={"url": full},
                      headers={"X-PN-Auth": auth, "User-Agent": UA}, timeout=(20, 60), allow_redirects=False)
    if r.status_code != 200:
        raise RuntimeError(f"국내 서버 경유 실패 {r.status_code}: {r.text[:160]}")
    d = r.json()
    return _Relayed(int(d.get("status", 0)), base64.b64decode(d.get("body", "")))


def http_get(url, params=None, timeout=40, tries=3):
    host = re.sub(r"^https?://([^/]+).*", r"\1", url).lower()
    relayable = any(host.endswith(h) for h in RELAY_HOSTS) and bool(WP_USER and WP_PASS)
    if relayable and host in RELAY_STATE["direct_down"] and not RELAY_STATE["relay_down"]:
        try:                                  # 이번 실행에서 이미 직접 접속이 막힌 곳 → 바로 경유
            return relay_get(url, params)
        except Exception as e:
            RELAY_STATE["relay_down"] = True
            log("  (국내 서버 경유도 실패)", mask(str(e))[:140])
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, params=params, headers={"User-Agent": UA},
                             timeout=(12, timeout) if relayable else timeout)
            return r
        except Exception as e:
            last = e
            if relayable and not RELAY_STATE["relay_down"]:
                break                          # 기다리며 재시도하는 대신 국내 서버 경유로
            time.sleep(4 * (i + 1))
    if relayable and not RELAY_STATE["relay_down"]:
        RELAY_STATE["direct_down"].add(host)
        try:
            r = relay_get(url, params)
            log(f"  ({host} 직접 접속 실패 → 국내 서버 경유로 받음)")
            return r
        except Exception as e:
            RELAY_STATE["relay_down"] = True
            log("  (국내 서버 경유도 실패)", mask(str(e))[:140])
    raise last


def records(text):
    """XML이든 JSON이든 '제목이 있는 항목'들을 dict 목록으로 뽑아냄"""
    text = (text or "").strip()
    out = []
    if not text or text[:200].lower().startswith(("<!doctype", "<html")) or "<html" in text[:300].lower():
        return out   # 빈 응답·오류 페이지는 '자료 없음'으로 처리
    if text.startswith("{") or text.startswith("["):
        def walk(o):
            if isinstance(o, dict):
                keys = {k.lower() for k in o}
                if keys & {"title", "subject", "sj", "nttsj", "prfnm", "movienm"}:
                    out.append({k: (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)) for k, v in o.items()})
                    return
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        try:
            data = json.loads(text, strict=False)
        except ValueError:
            fixed = re.sub(r",\s*([}\]])", r"\1", text)          # 끝에 남은 쉼표
            fixed = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", fixed)  # 깨진 제어문자
            fixed = re.sub(r'(?<=[:\[,])\s*(?=[,\]}])', ' null', fixed)  # 빈 값
            data = json.loads(fixed, strict=False)
        walk(data)
        return out
    root = ET.fromstring(text)
    for el in root.iter():
        kids = list(el)
        if kids and any(k.tag.lower() in ("title", "subject", "sj", "nttsj", "prfnm", "movienm") for k in kids):
            out.append({k.tag: (k.text or "") for k in kids})
    return out


BODY_HINT = re.compile(r"articlebody|article_body|article-body|articleBody|article_txt|article_view|article-view|"
                       r"news_body|news-body|news_view|newsview|news_cnt|newsct|view_con|view-con|view_content|"
                       r"story-news|story_body|art_txt|cont_area|par|article_content|article-content|dic_area|text_area", re.I)


def page_text(url):
    """원문 페이지에서 본문 글자 추출. 여러 방법 중 가장 긴 본문을 고름
    (JSON-LD articleBody → 본문 상자(id/class 이름) → <article> → <p> 묶음 → 요약 메타)"""
    try:
        r = http_get(url, timeout=30)
        if not r.encoding or r.encoding.lower() in ("iso-8859-1", "ascii"):
            r.encoding = r.apparent_encoding or "utf-8"
        h = r.text
        cands = []
        for m in re.finditer(r'(?is)<script[^>]+application/ld\+json[^>]*>(.*?)</script>', h):
            for b in re.findall(r'"articleBody"\s*:\s*"((?:\\.|[^"\\])*)"', m.group(1)):
                try:
                    cands.append(json.loads('"' + b + '"'))
                except Exception:
                    pass
        for m in re.finditer(r'(?is)<(div|section|article)([^>]*)>', h):
            attrs = m.group(2)
            if "itemprop=\"articleBody\"" in attrs or BODY_HINT.search(" ".join(re.findall(r'(?:id|class)=["\']([^"\']+)', attrs))):
                chunk = h[m.end():m.end() + 60000]
                end = re.search(r"(?is)</(div|section|article)>\s*(?:<!--[^>]*-->\s*)*</(div|section|article)>", chunk)
                cands.append(to_text(chunk[:end.start()] if end else chunk[:20000]))
        m = re.search(r"(?is)<article[^>]*>(.*?)</article>", h)
        if m:
            cands.append(to_text(m.group(1)))
        paras = [to_text(x) for x in re.findall(r"(?is)<p[^>]*>(.*?)</p>", h)]
        cands.append("\n".join(x for x in paras if len(x) > 30))
        cands = [re.sub(r"\s{3,}", "\n", c).strip() for c in cands if c]
        txt = max(cands, key=len) if cands else ""
        if len(txt) < 200:
            m = re.search(r'<meta[^>]+(?:property|name)=["\'](?:og:)?description["\'][^>]+content=["\']([^"\']+)', h, re.I)
            if m and len(html.unescape(m.group(1))) > len(txt):
                txt = html.unescape(m.group(1))
        return txt[:6000], h
    except Exception:
        return "", ""


def src_policy():
    items = fetch_press()
    out = []
    for it in items:
        if get(it, "GroupingCode").lower() != "brief" and not is_type1(get(it, "KoglType")):
            continue
        body = to_text(get(it, "DataContents", "Contents"))
        dept = get(it, "MinisterCode", "DeptName") or "정부"
        out.append({"sid": get(it, "NewsItemId", "NewsId", "OriginalUrl") or get(it, "Title"), "kind": "press",
                    "dept": dept, "title": get(it, "Title"),
                    "subtitle": " / ".join(x for x in [get(it, "SubTitle1"), get(it, "SubTitle2")] if x),
                    "date": get(it, "ApproveDate", "ModifyDate"), "body": body, "url": get(it, "OriginalUrl"),
                    "html": get(it, "DataContents", "Contents"),
                    "credit": f"{dept} 보도자료 (대한민국 정책브리핑)",
                    "photo_caption": f"사진={dept} 제공(대한민국 정책브리핑)", "limit_key": "policy"})
    return out


# 정책브리핑 '보도자료' 전체(모든 부처). 정책뉴스(하루 10건 안팎)와 달리 평일 하루 100건 넘게 나온다.
# 2026-12-29: 일반 기사 재료가 하루 몇 건뿐이라 추가. 공공데이터포털에서 이 서비스의 활용신청이 돼 있어야 받아진다.
PRESS_ALL_API = "https://apis.data.go.kr/1371000/pressReleaseService/pressReleaseList"


def src_press_all():
    try:
        items = fetch_press(PRESS_ALL_API)
    except Exception as e:
        msg = mask(str(e))[:220]
        log("  [정책브리핑 보도자료] 받지 못함:", msg)
        if any(w in msg for w in ("SERVICE_KEY_IS_NOT_REGISTERED", "PERMISSION", "ACCESS_DENIED", "등록되지", "권한", " 30", " 20", "401", "403")):
            log("  → 공공데이터포털에서 '정책브리핑 보도자료' 서비스 활용신청이 필요해 보임")
        return []
    out = []
    for it in items:
        body = to_text(get(it, "DataContents", "Contents"))
        title = get(it, "Title")
        if len(body) < 400 or not title:
            continue
        dept = get(it, "MinisterCode", "DeptName") or "정부"
        free = is_type1(get(it, "KoglType"))          # 자유 이용 표시가 있을 때만 원문 사진을 쓴다
        out.append({"sid": "pr:" + (get(it, "NewsItemId", "NewsId", "OriginalUrl") or title), "kind": "press",
                    "dept": dept, "title": title,
                    "subtitle": " / ".join(x for x in [get(it, "SubTitle1"), get(it, "SubTitle2")] if x),
                    "date": get(it, "ApproveDate", "ModifyDate"), "body": body, "url": get(it, "OriginalUrl"),
                    "html": get(it, "DataContents", "Contents") if free else "", "no_photo": not free,
                    "credit": f"{dept} 보도자료 (대한민국 정책브리핑)",
                    "photo_caption": f"사진={dept} 제공(대한민국 정책브리핑)" if free else "", "limit_key": "policy"})
    return out[:80]


def probe(name, base, ops, params):
    """API 설명서에 호출 경로가 안 나와 있어서, 흔한 경로를 차례로 시도해 맞는 것을 찾음"""
    last = ""
    for op in ops:
        try:
            r = http_get(base + op, params=params, tries=1)
        except Exception as e:
            last = str(e)
            continue
        if r.status_code == 200 and "NO_OPENAPI_SERVICE_ERROR" not in r.text and "SERVICE ERROR" not in r.text[:300]:
            log(f"  [{name}] 호출 경로 확인: {base + op}")
            return r
        last = f"{r.status_code} {r.text[:120]}"
    raise RuntimeError(mask(f"{name} 호출 경로를 찾지 못함 (마지막 응답: {last})"))


def _ministry(name, url, params, limit_key="ministry", ops=("",)):
    r = probe(name, url, ops, params)
    out = []
    for it in records(r.text):
        title = get(it, "title", "subject", "sj", "nttSj")
        link = get(it, "viewUrl", "link", "url", "detailUrl", "linkUrl")
        raw = get(it, "content", "contents", "cn", "nttCn", "body")
        date = get(it, "pressDt", "regDt", "regDate", "date", "writeDate", "reg_date", "pubDate")
        body = to_text(raw)
        page_html = raw
        if len(body) < 300 and link:  # 본문이 API에 없으면 원문 페이지에서
            body, page_html = page_text(link)
        out.append({"sid": f"{name}:{get(it, 'id', 'nttId', 'seq', 'no') or link or title}", "kind": "press",
                    "dept": name, "title": title, "subtitle": "", "date": date, "body": body, "url": link,
                    "html": page_html or "", "credit": f"{name} 보도자료",
                    "photo_caption": f"사진={name} 제공", "limit_key": limit_key})
    return out


def src_ministries():
    today = datetime.now(KST)
    y = today - timedelta(days=1)
    out = []
    jobs = [
        ("재정경제부", "https://apis.data.go.kr/1053000/brief",
         {"serviceKey": DATA_KEY, "start_date": y.strftime("%Y%m%d"), "end_date": today.strftime("%Y%m%d"),
          "page_no": 1, "page_unit": 20, "result_type": "json"}),
        ("과학기술정보통신부", "https://apis.data.go.kr/1721000/msitpressreleaseinfo",
         {"ServiceKey": DATA_KEY, "pageNo": 1, "numOfRows": 15, "returnType": "json"}),
        ("중소벤처기업부", "https://apis.data.go.kr/1421000/mssPressService_v2",
         {"serviceKey": DATA_KEY, "pageNo": 1, "numOfRows": 15,
          "startDate": y.strftime("%Y-%m-%d"), "endDate": today.strftime("%Y-%m-%d")}),
    ]
    OPS = {"재정경제부": ("/list",),
           "과학기술정보통신부": ("/pressReleaseList",),
           "중소벤처기업부": ("/getPressList_v2",)}
    for name, url, params in jobs:
        try:
            got = _ministry(name, url, params, ops=OPS[name])
            log(f"[{name}] {len(got)}건")
            out += got
        except Exception as e:
            log(f"  [{name}] 받기 실패:", mask(str(e))[:200])
    # 외교부 보도자료 API는 호출 경로가 공개돼 있지 않아 제외 (외교부 보도자료는 정책브리핑으로 들어옴)
    return out


def src_weather():
    today = datetime.now(KST)
    r = http_get("https://apis.data.go.kr/1360000/WthrWrnInfoService/getWthrWrnMsg",
                 params={"ServiceKey": DATA_KEY, "pageNo": 1, "numOfRows": 10, "dataType": "JSON", "stnId": 108,
                         "fromTmFc": (today - timedelta(days=1)).strftime("%Y%m%d"),
                         "toTmFc": today.strftime("%Y%m%d")})
    if r.status_code != 200:
        raise RuntimeError(mask(f"기상특보 API 오류 {r.status_code}: {r.text[:200]}"))
    try:
        items = r.json()["response"]["body"]["items"]["item"]
    except Exception:
        return []
    out = []
    for it in items if isinstance(items, list) else [items]:
        it = {k: str(v) for k, v in it.items()}
        body = "\n".join(it.get(k, "") for k in ("t1", "t2", "t3", "t4", "t5", "t6", "t7", "other") if it.get(k))
        if len(body) < 80:
            continue
        out.append({"sid": f"weather:{str(it.get('tmFc'))[:8]}", "kind": "data", "dept": "기상청",
                    "title": f"기상청 기상특보 통보문 (발표 {it.get('tmFc')})", "subtitle": "", "date": it.get("tmFc", ""),
                    "body": body, "url": "https://www.weather.go.kr/w/special-report/overall.do", "html": "",
                    "credit": "기상청 기상특보 통보문", "photo_caption": "", "hint": "society",
                    "limit_key": "weather"})
    out.sort(key=lambda x: x["sid"], reverse=True)
    return out[:1]  # 가장 최근 통보문 하나만


def src_movie():
    if not KOBIS_KEY:
        return []
    d = (datetime.now(KST) - timedelta(days=1)).strftime("%Y%m%d")
    r = http_get("https://www.kobis.or.kr/kobisopenapi/webservice/rest/boxoffice/searchDailyBoxOfficeList.json",
                 params={"key": KOBIS_KEY, "targetDt": d})
    rows = r.json().get("boxOfficeResult", {}).get("dailyBoxOfficeList", [])
    if not rows:
        return []
    lines = [f"{x['rank']}위 {x['movieNm']} | 개봉일 {x.get('openDt','')} | 일 관객 {x['audiCnt']}명 | 누적 관객 {x['audiAcc']}명 | "
             f"매출액 점유율 {x.get('salesShare','')}% | 순위 변동 {x.get('rankInten','')} | 신규진입 {x.get('rankOldAndNew','')}"
             for x in rows]
    body = f"영화진흥위원회 영화관입장권통합전산망 일별 박스오피스 ({d[:4]}년 {int(d[4:6])}월 {int(d[6:])}일 기준)\n" + "\n".join(lines)
    return [{"sid": f"movie:{d}", "kind": "data", "dept": "영화진흥위원회", "title": f"{d} 일별 박스오피스",
             "subtitle": "", "date": d, "body": body, "url": "https://www.kobis.or.kr", "html": "",
             "credit": "영화진흥위원회 영화관입장권통합전산망(KOBIS)", "photo_caption": "",
             "hint": "entertainment", "limit_key": "movie"}]


def src_stage():
    if not KOPIS_KEY or datetime.now(KST).weekday() != 0:  # 매주 월요일, 지난주 예매 순위
        return []
    end = datetime.now(KST) - timedelta(days=1)
    start = end - timedelta(days=6)
    rows = []
    for extra in ({}, {"ststype": "week"}, {"ststype": "day"}):
        r = http_get("http://www.kopis.or.kr/openApi/restful/boxoffice",
                     params=dict({"service": KOPIS_KEY, "stdate": start.strftime("%Y%m%d"),
                                  "eddate": end.strftime("%Y%m%d")}, **extra))
        rows = records(r.text)[:10]
        if rows:
            break
    if not rows:
        log("  [KOPIS] 결과 없음:", r.text[:150])
        return []
    lines = [f"{get(x,'rnum')}위 {get(x,'prfnm')} | 장르 {get(x,'cate')} | 공연기간 {get(x,'prfpd')} | "
             f"공연장 {get(x,'prfplcnm')} | 지역 {get(x,'area')}" for x in rows]
    poster = _abs(get(rows[0], "poster"), "http://www.kopis.or.kr")
    body = f"공연예술통합전산망(KOPIS) 예매 순위 ({start:%Y년 %m월 %d일}~{end:%m월 %d일})\n" + "\n".join(lines)
    return [{"sid": f"stage:{end:%Y%m%d}", "kind": "data", "dept": "공연예술통합전산망(KOPIS)",
             "title": "주간 공연 예매 순위", "subtitle": "", "date": end.strftime("%Y%m%d"), "body": body,
             "url": "https://www.kopis.or.kr", "html": f'<img src="{poster}">' if poster else "",
             "credit": "(재)예술경영지원센터 공연예술통합전산망(www.kopis.or.kr)",
             "photo_caption": f"포스터=공연예술통합전산망(KOPIS) 제공", "hint": "entertainment", "limit_key": "stage"}]


HOT_WORDS = ("지원금", "지급", "신청", "접수", "인상", "인하", "세금", "연말정산", "환급", "연금", "건강보험", "부동산", "아파트",
             "대출", "금리", "청년", "청약", "할인", "무료", "수당", "요금", "시행", "변경", "단속", "과태료", "일정", "최대",
             "소득", "일자리", "채용", "휴일", "교통", "KTX", "GTX", "물가", "전기", "가스", "의료", "병원", "날씨", "한파", "폭설")


def demand_score(src):
    """독자 수요 점수: 검색 화제(트렌드)는 검색량, 보도자료는 생활에 직접 닿는 단어가 많을수록 높게"""
    kind = src.get("kind")
    if kind == "trend":
        t = src.get("traffic", 0) or 0
        return 100 + min(60, len(str(t)) * 10)          # 1천+ → 140, 1만+ → 150, 10만+ → 160
    text = src.get("title", "") + " " + src.get("subtitle", "")
    hits = sum(1 for w in HOT_WORDS if w in text)
    if kind == "data":
        return 90 if src.get("limit_key") == "weather" else 70
    return 60 + min(40, hits * 12)


def src_trends():
    """구글 트렌드 실시간 인기 검색어 → 서로 다른 언론 2곳 이상이 보도한 주제만"""
    r = http_get("https://trends.google.com/trending/rss", params={"geo": "KR"})
    root = ET.fromstring(r.text)
    ns = {"ht": "https://trends.google.com/trending/rss"}
    out = []
    for item in root.iter("item"):
        kw = (item.findtext("title") or "").strip()
        if not kw or any(w in kw for w in HARD_EXCLUDE):
            continue
        traffic = 0
        for n in item.iter():
            if n.tag.endswith("approx_traffic"):
                traffic = int(re.sub(r"[^0-9]", "", n.text or "") or 0)
        news = []
        for n in item.iter():
            if n.tag.endswith("news_item"):
                t = u = s = ""
                for c in n:
                    if c.tag.endswith("news_item_title"):
                        t = html.unescape(c.text or "")
                    elif c.tag.endswith("news_item_url"):
                        u = c.text or ""
                    elif c.tag.endswith("news_item_source"):
                        s = c.text or ""
                if u and s:
                    news.append((t, u, s))
        # 근거는 한국어 보도만 사용 (해외 경기·해외 이슈도 한국 언론 2곳 이상이 다뤘으면 기사로 씀)
        news = [x for x in news if re.search(r"[가-힣]", x[0] or "")]
        outlets = {s for _, _, s in news}
        if len(outlets) < 2:
            continue
        texts, used = [], []
        for t, u, s in news[:6]:
            txt, _ = page_text(u)
            if len(txt) > 150:
                texts.append(f"[{s}] {t}\n{txt[:2500]}")
                used.append((s, u))
        if len({s for s, _ in used}) < 2:
            continue
        out.append({"sid": f"trend:{datetime.now(KST):%Y%m%d}:{kw}", "kind": "trend",
                    "dept": "·".join(dict.fromkeys(s for s, _ in used)), "title": kw, "subtitle": "",
                    "date": datetime.now(KST).strftime("%Y%m%d"), "body": "\n\n".join(texts), "url": used[0][1],
                    "urls": used, "html": "", "credit": "", "photo_caption": "", "limit_key": "trend",
                    "traffic": traffic})
        if len(out) >= 20:   # 후보를 넉넉히 (걸러지는 화제가 많아 8건으로는 금방 바닥남)
            break
    out.sort(key=lambda x: -x.get("traffic", 0))   # 검색량 많은 화제부터
    return out



# ---------------------------------------------------------------- 여러 언론이 동시에 다루는 주요 뉴스
# 각 언론사가 공개하는 RSS(제목·링크 목록)를 모아, 서로 다른 언론 3곳 이상이 같은 일을 다루면 '지금 중요한 뉴스'로 본다.
# 기사 내용은 가져오지 않고 주제만 찾는 용도이며, 기사는 화제 기사와 똑같이 공통 사실만으로 새로 쓴다.
HOT_FEEDS = [
    ("연합뉴스", "https://www.yna.co.kr/rss/news.xml"),
    ("동아일보", "https://rss.donga.com/total.xml"),
    ("조선일보", "https://www.chosun.com/arc/outboundfeeds/rss/?outputType=xml"),
    ("한겨레", "https://www.hani.co.kr/rss/"),
    ("경향신문", "https://www.khan.co.kr/rss/rssdata/total_news.xml"),
    ("SBS", "https://news.sbs.co.kr/news/newsflashRssFeed.do?plink=RSSREADER"),
    ("JTBC", "https://fs.jtbc.co.kr/RSS/newsflash.xml"),
    ("매일경제", "https://www.mk.co.kr/rss/30000001/"),
    ("한국경제", "https://www.hankyung.com/feed/all-news"),
    ("뉴시스", "https://www.newsis.com/RSS/sokbo.xml"),
    ("노컷뉴스", "https://rss.nocutnews.co.kr/nocutnews.xml"),
    ("세계일보", "https://www.segye.com/Articles/RSSList/segye_recent.xml"),
    ("국민일보", "https://www.kmib.co.kr/rss/data/kmibRssAll.xml"),
    ("머니투데이", "https://rss.mt.co.kr/mt_news.xml"),
    ("서울신문", "https://www.seoul.co.kr/xml/rss/rss_top.xml"),
    ("YTN", "https://www.ytn.co.kr/rss/total.xml"),
]
_HOT_STOP = {"단독", "속보", "종합", "영상", "포토", "사진", "오늘", "내일", "어제", "올해", "내년", "지난해", "관련", "논란", "발표",
             "정부", "한국", "국내", "최대", "최초", "이유", "결국", "현장", "인터뷰", "뉴스", "기자", "이번", "지금", "우리"}
_JOSA = ("에서", "에게", "으로", "까지", "부터", "은", "는", "이", "가", "을", "를", "의", "에", "와", "과", "도", "로", "만")


def _hot_tokens(title):
    """제목에서 주제어 후보(조사 뗀 2글자 이상 낱말)"""
    out = set()
    for w in re.findall(r"[가-힣A-Za-z0-9]{2,}", re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", html.unescape(title or ""))):
        for j in _JOSA:
            if len(w) - len(j) >= 2 and w.endswith(j):
                w = w[: -len(j)]
                break
        if w not in _HOT_STOP and not w.isdigit():
            out.add(w)
    return out


def _hot_items():
    items, ok = [], []
    limit = datetime.now(timezone.utc) - timedelta(hours=8)
    for name, url in HOT_FEEDS:
        try:
            r = http_get(url, timeout=12, tries=1)
            if r.status_code != 200:
                continue
            root = ET.fromstring(r.content)
            n = 0
            for it in list(root.iter("item"))[:60]:
                t = html.unescape(re.sub("<[^>]+>", "", it.findtext("title") or "")).strip()
                u = (it.findtext("link") or "").strip()
                if not t or not u.startswith("http") or any(w in t for w in HARD_EXCLUDE):
                    continue
                try:
                    d = parsedate_to_datetime(it.findtext("pubDate") or "")
                    if d.tzinfo is None:
                        d = d.replace(tzinfo=KST)
                    if d < limit:
                        continue
                except Exception:
                    d = datetime.now(timezone.utc)
                items.append({"o": name, "t": t, "u": u, "d": d, "k": _hot_tokens(t), "b": _bigrams(t)})
                n += 1
            if n:
                ok.append(f"{name} {n}")
        except Exception:
            continue
    log(f"  [주요 뉴스] 읽은 언론: {', '.join(ok) if ok else '없음'}")
    return items


def _hot_clusters(items):
    """같은 일을 다룬 제목끼리 묶기: 제목 글자 겹침이 크거나, 주제어가 2개 이상 겹치면 같은 묶음"""
    clusters = []
    for it in sorted(items, key=lambda x: x["d"]):
        best = None
        for c in clusters:
            for m in c:
                if m["o"] == it["o"] and m["u"] == it["u"]:
                    continue
                inter = len(it["b"] & m["b"])
                sim = inter / max(1, min(len(it["b"]), len(m["b"])))
                if sim >= 0.5 or (len(it["k"] & m["k"]) >= 2 and sim >= 0.28):
                    best = c
                    break
            if best:
                break
        (best.append(it) if best is not None else clusters.append([it]))
    return clusters


def src_hot():
    """서로 다른 언론 3곳 이상이 지금 함께 다루는 뉴스 → 화제 기사와 같은 방식(공통 사실만)으로 작성"""
    done = set(load_state())
    today = datetime.now(KST).strftime("%Y%m%d")
    cands = []
    for c in _hot_clusters(_hot_items()):
        outlets = list(dict.fromkeys(m["o"] for m in c))
        if len(outlets) < 3:
            continue
        cnt = {}
        for o in outlets:
            for k in set().union(*[m["k"] for m in c if m["o"] == o]):
                cnt[k] = cnt.get(k, 0) + 1
        if not cnt:
            continue
        def _pos(k):                                              # 제목 앞쪽에 나오는 낱말을 우선(대개 인물·기관 이름)
            ps = [m["t"].find(k) for m in c if k in m["t"]]
            return sum(ps) / len(ps) if ps else 99
        cnt = {k: v for k, v in cnt.items() if not re.search(r"[0-9]", k)} or cnt
        top = sorted(cnt, key=lambda k: (-cnt[k], _pos(k)))[:2]   # 가장 많은 언론이 제목에 쓴 낱말 2개 = 이 묶음의 이름표
        if cnt[top[0]] < 2 or any(w in k for k in top for w in HARD_EXCLUDE):
            continue
        cands.append((len(outlets), "+".join(sorted(top)), c))
    cands.sort(key=lambda x: -x[0])
    out, seen = [], set()
    for n_out, kw, c in cands:
        sid = f"hot:{today}:{kw}"
        if sid in done or kw in seen:
            continue
        seen.add(kw)
        head = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", max((m["t"] for m in c), key=len)).strip()   # 대표 제목(중복 확인·주제 전달용)
        texts, used = [], []
        for m in sorted(c, key=lambda x: -len(x["t"])):
            if m["o"] in {s for s, _ in used}:
                continue
            txt, _ = page_text(m["u"])
            if len(txt) > 300:
                texts.append(f"[{m['o']}] {m['t']}\n{txt[:2500]}")
                used.append((m["o"], m["u"]))
            if len(used) >= 5:
                break
        if len(used) < 2:
            continue
        out.append({"sid": sid, "kind": "trend", "hot": True, "dept": "·".join(s for s, _ in used), "title": head, "subtitle": "",
                    "date": today, "body": "\n\n".join(texts), "url": used[0][1], "urls": used, "html": "", "credit": "",
                    "photo_caption": "", "limit_key": "trend", "traffic": n_out * 3000})
        if len(out) >= 8:
            break
    return out


# ================================================================ 기사 작성 (출처 유형별 지시문)
PROMPT_TREND = """당신은 한국 인터넷신문 '프라임뉴스코리아'의 기자다. 아래는 화제 키워드 '{title}'에 대해 여러 언론이 보도한 내용이다.
둘 이상의 언론이 공통으로 전한 '사실'만 골라 짧은 스트레이트 기사를 새로 쓴다.

[절대 규칙]
1. 원문 문장·표현·구성을 따라 쓰지 않는다. 사실만 뽑아 완전히 새 문장으로 쓴다. 따옴표 인용은 공식 발언 1개 이하, 20자 이내.
2. 한 언론만 전한 내용, 추측, 의견, 평가, 루머는 쓰지 않는다. 숫자·날짜·이름은 원문 그대로.
3. 본문 첫 문장 또는 둘째 문장에 "○○ 등 언론 보도에 따르면"처럼 출처 언론을 밝힌다.
4. 다음에 해당하면 기사를 쓰지 말고 {{"skip": true, "reason": "이유"}}만 출력:
   - 자살·자해 관련 사건, 아동·청소년(만 19세 미만)이 피해자이거나 가해자로 연루된 사건
   - 일반인(공인이 아닌 사람)이나 수사·재판 중인 피의자를 알아볼 수 있는 정보 없이는 기사를 쓸 수 없는 경우
   - 확인되지 않은 의혹·폭로·사생활(열애·결별 등은 소속사 등 당사자 측 공식 확인이 보도된 경우만 가능)
   - 공통 사실이 부족해 3문단을 채울 수 없는 경우
5. 제목은 검색에 잘 걸리고 검색 결과에서 눌러 보게 쓴다. 형식은 종합일간지·통신사의 한 줄 기사 제목(카드뉴스·광고 문구처럼 쓰지 않는다).
   - 사람들이 검색창에 칠 핵심어(인물·기관·회사·제품·지역·제도 이름)를 제목 맨 앞에 두고, 화제 키워드 '{title}'(또는 그 정식 명칭)를 반드시 넣는다.
   - 함께 검색될 낱말을 1~2개 더 담는다(예: 인물이면 무슨 일인지 '이혼·계약·복귀·판결', 제도면 '대상·금액·신청·시행일', 경기면 '상대·점수·결과').
   - 누가 무엇을 했는지와 가장 중요한 사실(결과·숫자·금액·날짜)을 구체적으로 쓴다. '관련 소식', '~에 대해' 같은 막연한 표현은 쓰지 않는다.
   - 당사자의 공식 발언이 핵심이면 짧게(15자 이내) 따옴표로 1개까지 넣을 수 있다.
   - 본문에 없는 내용, 과장, 추측은 금지. '충격·경악·소름·이것' 같은 낚시 낱말, 물음표 제목, 느낌표, '단독'·'속보' 표기 금지. 22~38자.
   - 키워드가 영문 소문자로 주어져도 제목에는 한국 언론의 정식 표기를 쓴다(예: 'kt'→'KT', 'lg'→'LG', 'vi'→'VI', 'pga'→'PGA'). 본문 3~6문단.
5-1. 사건·사고·재판·수사 기사는 쓸 수 있다. 다만 일반인과 피의자·피고인은 실명 대신 나이대와 성별('30대 남성 A씨')로만 쓰고(정치인·연예인·기업 대표·종교단체 대표처럼 널리 알려진 공인 본인만 실명 가능, 그 공범·주변 인물은 익명), 직장·학교·거주지처럼 누구인지 알아볼 수 있는 정보는 쓰지 않는다. 수사기관·법원·소방 등이 밝힌 사실(혐의, 처분, 판결, 피해 규모)만 쓰고, 범행 수법의 자세한 묘사와 피해자에 대한 묘사는 쓰지 않는다. 혐의 단계는 '~한 혐의를 받는다'로 쓴다.
5-2. 성범죄 사건(성인 대상)은 법원 판결이나 경찰·검찰의 공식 발표가 보도된 경우에만 쓴다. 피해자의 나이대 외에는 어떤 정보(직업·직장·관계의 구체적 내용·지역의 세부 위치)도 쓰지 않고, 범행 장면·수법·횟수의 묘사 없이 죄명과 처분(입건·구속·기소·형량)만 쓴다. 피해자의 행동을 탓하거나 가해자의 사정을 변호하는 표현, '몹쓸 짓' 같은 완곡한 표현은 쓰지 않는다. 이 조건을 지킬 수 없으면 skip.
6. 인물 이름은 원문에 나온 성과 이름을 정확히 쓴다. 팀 이름·도시 이름을 사람 이름처럼 붙이지 않는다(예: 'Orlando Magic의 Franz Wagner'는 '올랜도 매직의 프란츠 바그너'). 외국 인물·팀은 한국 언론에서 쓰는 표기를 따른다.
7. 해외 스포츠·해외 연예도 쓸 수 있다. 외국 선수·팀·리그 이름은 한국 언론 표기를 그대로 따른다.

[분류] category는 다음 중 기사 내용에 가장 맞는 하나의 영문 슬러그 (날씨·신제품 출시(자동차·휴대폰 등)는 life, 스포츠 경기·선수는 sports, 연예인·방송은 entertainment, 교통사고·화재 같은 사건·사고는 issue):
{cats}

[출력] JSON 하나만: {{"title": "", "summary": "", "paragraphs": [""], "category": "", "tags": ["사람들이 실제로 검색할 핵심어 3~5개"], "image_query": "자료사진 검색어 3개를 | 로 구분(각각 영어 2~4단어, 구체적인 것부터 일반적인 것 순서). 사람 얼굴이 나오지 않는 장소·사물·원경 위주, 사람 이름·회사명·브랜드·나라 이름 금지. 예: 재판·판결 → courtroom gavel | justice scales desk | law books. 국회·정치 → podium microphones | empty conference hall seats | document signing hands. 수사·경찰 → police car lights night | police tape | handcuffs table. 집회 → protest crowd back view | megaphone hand | candlelight vigil crowd. 특정 회사 제품 기사면 제품 대신 배경 장면: city road traffic night", "place": {{"name": "기사의 중심이 특정 기관·건물·장소·경기장일 때만 그 한국어 이름(예: 대법원, 국회의사당, 헌법재판소, 서울중앙지방법원, 인천국제공항, 포항스틸야드). 아니면 빈 문자열", "en": "그 영어 공식 이름(예: Supreme Court of Korea). 모르면 빈 문자열"}}, "person": {{"name": "기사가 연예인·방송인·운동선수 '한 사람'에 관한 것일 때만 그 사람의 한국어 이름(활동명). 여러 명이거나 그룹·작품·일반인이면 빈 문자열", "role": "그 사람의 직업 한 단어 (가수/배우/방송인/코미디언/아이돌/운동선수 등)", "context": ["기사에 나온 그 사람의 소속 그룹·소속팀·소속사·대표작 이름 (한국어, 최대 4개)"]}}}}

[언론 보도 모음]
{body}
"""

# 주요 뉴스(언론 3곳 이상 공통)는 검색어가 아니라 '한 가지 사건'이 주제이므로, 키워드 대신 사건의 중심 이름을 제목에 넣게 한다
PROMPT_HOT = (PROMPT_TREND
              .replace("아래는 화제 키워드 '{title}'에 대해 여러 언론이 보도한 내용이다.",
                       "아래는 여러 언론이 지금 함께 보도하고 있는 한 가지 사안('{title}' 건)에 대한 보도 내용이다. 이 한 가지 사안만 다루고, 묶음에 다른 사안의 기사가 섞여 있으면 그 기사는 무시한다.")
              .replace("화제 키워드 '{title}'(또는 그 정식 명칭)를 반드시 넣는다.",
                       "이 사안의 중심 인물·기관·회사의 이름을 반드시 넣는다."))
assert PROMPT_HOT != PROMPT_TREND and PROMPT_HOT.count("{title}") == 1

PROMPT_DATA = """당신은 한국 인터넷신문 '프라임뉴스코리아'의 기자다. 아래 '{dept}'의 공식 데이터만 근거로 스트레이트 기사를 쓴다.

[절대 규칙]
1. 데이터에 있는 숫자·이름·날짜만 쓴다. 데이터에 없는 배경 설명, 전망, 평가, 줄거리, 출연진 등은 쓰지 않는다.
2. 숫자는 데이터 표기를 그대로 옮기고(천 단위 쉼표 허용), 새로 계산한 숫자를 만들지 않는다.
3. 첫 문장에 출처 기관과 기준일을 밝힌다. 순위 데이터면 1위부터 주요 순위를 소개한다.
4. 제목 40자 이내, 본문 3~6문단. 객관적 기사체.

[분류] category는 다음 중 하나의 영문 슬러그:
{cats}

[출력] JSON 하나만: {{"title": "", "summary": "", "paragraphs": [""], "category": "", "tags": ["사람들이 실제로 검색할 핵심어 3~5개"], "image_query": "자료사진 검색어 3개를 | 로 구분(각각 영어 2~4단어, 구체적인 것부터 일반적인 것 순서). 사람 얼굴이 나오지 않는 장소·사물·원경 위주, 사람 이름·회사명·브랜드·나라 이름 금지. 예: 재판·판결 → courtroom gavel | justice scales desk | law books. 국회·정치 → podium microphones | empty conference hall seats | document signing hands. 수사·경찰 → police car lights night | police tape | handcuffs table. 집회 → protest crowd back view | megaphone hand | candlelight vigil crowd. 특정 회사 제품 기사면 제품 대신 배경 장면: city road traffic night", "place": {{"name": "기사의 중심이 특정 기관·건물·장소·경기장일 때만 그 한국어 이름(예: 대법원, 국회의사당, 헌법재판소, 서울중앙지방법원, 인천국제공항, 포항스틸야드). 아니면 빈 문자열", "en": "그 영어 공식 이름(예: Supreme Court of Korea). 모르면 빈 문자열"}}}}

[데이터]
{body}
"""


def write_any(model, src):
    cats = "\n".join(f"- {k}: {v}" for k, v in CATEGORIES.items())
    if src["kind"] == "press":
        return write_article(model, {"dept": src["dept"], "title": src["title"], "subtitle": src.get("subtitle", ""),
                                     "date": src.get("date", ""), "body": src["body"][:7000]})
    tmpl = (PROMPT_HOT if src.get("hot") else PROMPT_TREND) if src["kind"] == "trend" else PROMPT_DATA
    prompt = tmpl.format(cats=cats, title=src["title"], dept=src["dept"], body=src["body"][:9000])
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.3, "responseMimeType": "application/json"}}
    return gemini_json(model, body)


FACT_PROMPT = """너는 신문사 교열·팩트체크 담당이다. 아래 [기사]가 [근거 자료]에 있는 사실만으로 쓰였는지 검사한다.

다음은 '문제'로 본다:
1. 사람 이름·직함·소속, 기관·회사·팀 이름이 근거 자료와 다르거나 근거에 없음
2. 숫자·금액·비율·날짜·순위가 근거와 다름
3. 근거에 없는 사실·주장·인용문·평가를 지어냄
4. 누가 한 말·행동인지 바뀜, 원인·결과를 근거와 다르게 단정
5. 제목이 본문·근거보다 과장되거나 사실과 다름

다음은 문제가 아니다: 같은 뜻을 다른 말로 바꿔 쓴 것, 문장 순서를 바꾼 것, 근거에 있는 내용을 요약·생략한 것, '~했다고 밝혔다' 같은 전달 표현.

JSON 하나만 출력: {{"ok": true 또는 false, "problems": ["문제를 한 줄씩, 없으면 빈 목록"]}}

[근거 자료]
{source}

[기사]
제목: {title}
{body}
"""


def fact_check(model, art, src):
    """기사를 근거 자료와 한 번 더 대조. 반환: 문제 목록 (빈 목록이면 통과). Gemini 오류면 예외."""
    source = (src["title"] + "\n" + src.get("subtitle", "") + "\n" + src["body"])[:14000]
    body = "\n".join(art.get("paragraphs", []))
    prompt = FACT_PROMPT.format(source=source, title=art.get("title", ""), body=body)
    res = gemini_json(model, {"contents": [{"parts": [{"text": prompt}]}],
                              "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}})
    if isinstance(res, dict) and res.get("ok") is True:
        return []
    probs = res.get("problems") if isinstance(res, dict) else None
    return [str(p) for p in (probs or ["검수 결과를 읽지 못함"])][:5]


def check(art, src):
    """문제가 있으면 이유 목록 (있으면 그 기사는 올리지 않음)"""
    if art.get("skip"):
        return [f"AI가 제외 판단: {art.get('reason', '')}"]
    if art.get("category") not in CATEGORIES and src.get("hint"):
        art["category"] = src["hint"]
    if src.get("kind") == "trend" and art.get("category") not in CATEGORIES:
        art["category"] = "issue"   # 트렌드 기사는 AI 분류를 따르고, 분류가 이상할 때만 '이슈'로
    problems = verify(art, src["title"] + "\n" + src.get("subtitle", "") + "\n" + src["body"])
    problems = [p for p in problems if not p.startswith("주의 단어")]
    gen = art.get("title", "") + "\n" + "\n".join(art.get("paragraphs", []))
    for w in HARD_EXCLUDE:
        if w in gen:
            problems.append(f"제외 주제: {w}")
    return problems


# ================================================================ 중복 방지 · 발행 간격
GAP_MIN = int(os.environ.get("GAP_MIN", "15"))        # 기사 사이 최소 간격(분)
RUN_CAP = int(os.environ.get("RUN_CAP", "2"))         # 한 번 실행에 최대 기사 수 (자주 돌리는 대신 적게 → 화제 기사가 대기열에 밀리지 않게)
DAY_CAP = int(os.environ.get("DAY_CAP", "70"))        # 하루 최대 기사 수 (2026-12-28: 양은 70건 유지, 기사 구성만 바꿈 — 사용자 결정)
# 2026-12-28 구글 색인 보고서: '발견됨 - 색인 안 됨' 923쪽, '크롤링됨 - 색인 안 됨' 967쪽.
# 12/22 이후 기사(하루 50~70건, 대부분 주요 뉴스)는 400건 가까이 나갔는데 구글 노출이 합쳐 23회뿐이었고,
# 노출의 91%가 그 전 기사(정책 보도자료·검색 화제 기사)에서 나왔다. → 양은 그대로 두고, 큰 언론과 겹치는 주요 뉴스의 몫을 줄여 노출이 나오는 종류로 채움.
HOT_DAY_CAP = int(os.environ.get("HOT_DAY_CAP", "15"))   # 주요 뉴스(언론 3곳 이상 공통 보도)는 하루 최대 건수
HOT_STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state", "hot_count.json")


def hot_today(add=0):
    """오늘 올린 주요 뉴스 건수(읽기, add=1 이면 하나 늘려 저장)"""
    day = datetime.now(KST).strftime("%Y-%m-%d")
    try:
        with open(HOT_STATE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = {}
    n = int(d.get(day, 0))
    if add:
        n += add
        try:
            with open(HOT_STATE, "w", encoding="utf-8") as f:
                json.dump({day: n}, f)
        except Exception as e:
            log("  주요 뉴스 건수 저장 실패:", str(e)[:100])
    return n
SIM_LIMIT = 0.45                                       # 제목 유사도 이 이상이면 같은 기사로 봄


def _norm(t):
    t = html.unescape(re.sub("<[^>]+>", "", t or ""))
    return re.sub(r"[^0-9A-Za-z가-힣]", "", t)


def _bigrams(t):
    t = _norm(t)
    return {t[i:i + 2] for i in range(len(t) - 1)}


def similar(a, b):
    A, B = _bigrams(a), _bigrams(b)
    if not A or not B:
        return 0.0
    if min(len(A), len(B)) < 8:   # 'S&P 500'처럼 짧은 키워드는 포함 관계일 때만 같은 것으로
        na, nb = _norm(a).lower(), _norm(b).lower()
        return 1.0 if (na and nb and (na in nb or nb in na)) else 0.0
    return len(A & B) / min(len(A), len(B))


def recent_posts():
    """최근 3일 기사 제목과 발행시각(예약 포함)"""
    out = []
    for st in ("publish", "future"):
        try:
            for pg in (1, 2):
                rows = wp("GET", "posts", params={"per_page": 100, "page": pg, "status": st, "context": "edit",
                                                  "after": (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()})
                for r in rows:
                    t = (r.get("title") or {}).get("raw") or (r.get("title") or {}).get("rendered", "")
                    d = datetime.fromisoformat(r["date_gmt"]).replace(tzinfo=timezone.utc)
                    out.append({"id": r["id"], "title": t, "date": d, "status": st})
                if len(rows) < 100:
                    break
        except Exception as e:
            log(f"  (최근 기사 조회 실패: {st})", mask(str(e))[:120])
    return out


ISSUE_CAP = 1   # 같은 사안은 하루 1건. 정정·반론 보도가 나왔을 때만 2번째 허용
FIX_WORDS = ("정정보도", "정정 보도", "반론보도", "반론 보도", "정정", "바로잡", "오보")
# 여러 사안에 두루 나오는 낱말은 '같은 사안' 판단에서 뺀다 (대통령 기사 2건이 서로 다른 사안일 수 있음)
ISSUE_COMMON = {"대통령", "이재명", "정부", "국회", "여당", "야당", "민주당", "더불어민주당", "국민의힘", "경찰", "검찰",
                "법원", "서울", "한국", "미국", "중국", "일본", "오늘", "내일", "올해", "내년", "발표", "논란", "의혹"}


def same_issue_today(title, recent):
    """오늘 나간(예약 포함) 기사 중 이 제목과 주제어가 2개 이상 겹치는 기사 수"""
    k = _hot_tokens(title) - ISSUE_COMMON
    today = datetime.now(KST).date()

    def shared(other):   # '탄핵'과 '탄핵소추'처럼 한쪽이 다른 쪽에 들어 있어도 같은 낱말로 침
        other = other - ISSUE_COMMON
        return sum(1 for a in k if any(a in b or b in a for b in other))
    return sum(1 for r in recent if r["date"].astimezone(KST).date() == today and shared(_hot_tokens(r["title"])) >= 2)


def issue_blocked(title, recent):
    """같은 사안이 오늘 이미 나갔으면 막는다. 정정·반론 보도일 때만 2번째까지 허용. 반환: (막을지, 기존 건수)"""
    n = same_issue_today(title, recent)
    if n < ISSUE_CAP:
        return False, n
    if n == ISSUE_CAP and any(w in title for w in FIX_WORDS):
        return False, n
    return True, n


def is_dup(title, recent):
    for r in recent:
        if similar(title, r["title"]) >= SIM_LIMIT:
            return r["title"]
    return None


def publish_overdue(recent):
    """예약 시각이 지났는데 아직 예약 상태인 기사 발행 (서버 예약이 놓친 경우 대비)"""
    now = datetime.now(timezone.utc)
    for r in recent:
        if r["status"] == "future" and r["date"] <= now:
            try:
                wp("POST", f"posts/{r['id']}", json={"status": "publish"})
                r["status"] = "publish"
                log(f"  예약 지난 기사 발행: {r['title'][:40]}")
            except Exception as e:
                log("  예약 기사 발행 실패:", mask(str(e))[:120])


def next_slot(recent):
    """마지막 기사(예약 포함)로부터 GAP_MIN분 뒤. 지금보다 이르면 지금"""
    now = datetime.now(timezone.utc)
    last = max([r["date"] for r in recent], default=now - timedelta(days=1))
    return max(now + timedelta(minutes=1), last + timedelta(minutes=GAP_MIN))



def main():
    missing = [k for k, v in {"WP_USER": WP_USER, "WP_APP_PASSWORD": WP_PASS,
                              "GEMINI_API_KEY": GEMINI_KEY, "DATA_GO_KR_KEY": DATA_KEY}.items() if not v]
    if missing:
        log("❌ GitHub Secrets가 비어 있음:", ", ".join(missing))
        sys.exit(1)
    log(f"모드: {MODE} / {datetime.now(KST):%Y-%m-%d %H:%M} KST")
    try:
        wp_check()
        model = pick_model()
        MODEL_REF[0] = model
        log(f"[Gemini] 사용할 모델: {model}")
    except Exception as e:
        log("❌ 연결 실패:", mask(str(e)))
        sys.exit(1)

    sources = []
    for name, fn in [("정책브리핑", src_policy), ("정책브리핑 보도자료", src_press_all), ("부처 보도자료", src_ministries), ("기상특보", src_weather),
                     ("영화 박스오피스", src_movie), ("공연 예매", src_stage), ("구글 트렌드", src_trends),
                     ("주요 뉴스(언론 3곳 이상 공통)", src_hot)]:
        try:
            got = fn()
            log(f"[{name}] 후보 {len(got)}건")
            sources += got
        except Exception as e:
            log(f"❌ [{name}] 실패:", mask(str(e))[:200])
    sources.sort(key=lambda x: -demand_score(x))   # 독자 수요가 클 것 같은 기사부터
    if MODE == "test":
        for s_ in sources[:30]:
            log(f"  - ({s_['limit_key']}) [{s_['dept']}] {s_['title'][:50]} / 본문 {len(s_['body'])}자")
        log("✅ 연결 점검 완료 (test 모드라 올리지 않음)")
        return

    backfill_images()
    done = revive_git_failed(load_state())
    recent = recent_posts()
    publish_overdue(recent)
    today_kst = datetime.now(KST).date()
    today_count = sum(1 for r in recent if r["date"].astimezone(KST).date() == today_kst)
    queued = sum(1 for r in recent if r["status"] == "future")
    log(f"[발행 관리] 오늘 {today_count}건 / 예약 대기 {queued}건 / 간격 {GAP_MIN}분 / 1회 최대 {RUN_CAP}건 / 하루 최대 {DAY_CAP}건")
    # 하루 상한을 시간에 맞춰 고르게 배분: 지금 시각까지 쓸 수 있는 건수(budget).
    # 일반 기사는 budget까지만, 검색 화제(트렌드) 기사는 budget+3까지 먼저 내보낸다.
    now_kst = datetime.now(KST)
    mins_today = now_kst.hour * 60 + now_kst.minute
    budget = min(DAY_CAP, -(-DAY_CAP * (mins_today + 90) // 1440))
    log(f"[발행 관리] 지금 시각 기준 배분 {budget}건 (화제 기사는 {min(DAY_CAP, budget + 3)}건까지)")
    used = {}
    posted = 0
    skipped_done = 0
    budget_logged = False
    # 5건 중 1건은 일반 기사(정책·보도자료·날씨·영화 등) 몫으로 남긴다.
    # 화제 기사가 늘 배분량보다 3건 앞서 나가면서 일반 기사가 하루 종일 한 건도 못 나간 날이 있었음(2026-12-23).
    # 2026-12-28: 두 건 중 한 건은 일반 기사 몫(예전 5건 중 1건). 검색 노출이 실제로 나오는 쪽이 일반·검색 화제 기사였음.
    plain_turn = lambda: (today_count + posted) % 2 == 1
    # 주요 뉴스는 하루 HOT_DAY_CAP 건을 시간대에 나눠 내보낸다. 몫이 남아 있으면 먼저, 다 썼으면 건너뜀
    hot_allow = min(HOT_DAY_CAP, -(-HOT_DAY_CAP * (mins_today + 90) // 1440))
    hot_n = hot_today()
    sources.sort(key=lambda x: not x.get("hot") if hot_n < hot_allow else bool(x.get("hot")))
    hot_logged = False
    log(f"[발행 관리] 주요 뉴스 오늘 {hot_n}건 / 지금까지 허용 {hot_allow}건 (하루 최대 {HOT_DAY_CAP}건)")
    if plain_turn():
        sources.sort(key=lambda x: x["kind"] == "trend")   # 일반 기사를 앞으로(같은 종류 안의 순서는 그대로)
        log("  이번 차례는 일반 기사(정책·보도자료 등) 우선")
    for src in sources:
        lk = src["limit_key"]
        if posted >= RUN_CAP or today_count + posted >= DAY_CAP:
            log("  이번 실행 상한 도달 → 나머지는 다음 실행에서")
            break
        if today_count + posted >= budget:
            over = today_count + posted >= min(DAY_CAP, budget + 3)
            if over or (src["kind"] != "trend" and not plain_turn()):
                if not budget_logged:
                    log("  시간대 배분량을 다 씀 → 일반 기사는 다음 실행에서 (화제 기사만 우선)")
                    budget_logged = True
                continue
        if next_slot(recent) > datetime.now(timezone.utc) + timedelta(minutes=70):
            log("  예약이 1시간 넘게 밀려 있음 → 이번 실행은 여기까지")
            break
        if src["sid"] in done or used.get(lk, 0) >= PER_RUN.get(lk, 1):
            skipped_done += 1 if src["sid"] in done else 0
            continue
        if src.get("hot") and hot_n >= hot_allow:
            if not hot_logged:
                log(f"  주요 뉴스는 지금 시각 허용량({hot_allow}건)을 다 씀 → 다음 시간대에")
                hot_logged = True
            continue
        if src["kind"] == "trend":
            blocked, n_same = issue_blocked(src["title"], recent)
            if blocked:
                log(f"  같은 사안 기사가 오늘 이미 {n_same}건 → 제외(정정보도만 추가 허용): {src['title'][:40]}")
                done.append(src["sid"])
                save_state(done)
                continue
        dup = is_dup(src["title"], recent) if src["kind"] != "data" else None
        if dup:
            log(f"  중복(원문 제목) 제외: {src['title'][:40]} ≈ {dup[:40]}")
            done.append(src["sid"])
            continue
        if len(src["body"]) < 200:
            done.append(src["sid"])
            continue
        if src["kind"] != "trend" and any(w in src["title"] for w in HARD_EXCLUDE):
            done.append(src["sid"])
            continue
        log(f"▶ ({lk}) {src['dept']} | {src['title'][:60]}")
        try:
            art = write_any(model, src)
        except Exception as e:
            log("  기사 작성 실패:", mask(str(e))[:200])
            if GEMINI_FAILS[0] >= 2:
                log("  → Gemini 응답 없음이 2번 연속이라 이번 실행 종료 (다음 정시에 자동 재시도, 이번 기사들은 그때 다시 씀)")
                break
            continue
        problems = check(art, src)
        dup = is_dup(art.get("title", ""), recent) if src["kind"] != "data" else None
        if dup:
            problems.append(f"이미 비슷한 기사 있음: {dup[:40]}")
        if not problems and src["kind"] != "data":
            try:
                fc = fact_check(model, art, src)
            except Exception as e:
                log("  원문 대조 검수 못 함(다음 실행 때 다시):", mask(str(e))[:150])
                if GEMINI_FAILS[0] >= 2:
                    break
                continue
            if fc:
                problems += ["원문 대조 검수: " + p for p in fc]
            else:
                log("  원문 대조 검수 통과")
        if problems:
            log("  → 제외:", "; ".join(problems)[:300])
            done.append(src["sid"])
            save_state(done)
            continue

        if src["kind"] == "trend":
            names = "·".join(dict.fromkeys(s for s, _ in src["urls"]))
            source_txt = f"{names} 등 언론 보도 종합\n" + "\n".join(u for _, u in src["urls"])
            note = f"※ 이 기사는 {html.escape(names)} 등의 보도 내용을 종합해 AI 도구를 활용해 작성했습니다."
        else:
            source_txt = src["credit"] + (f"\n{src['url']}" if src.get("url") else "")
            note = f"※ 이 기사는 {html.escape(src['credit'])} 자료를 바탕으로 AI 도구를 활용해 작성했습니다."
        paras = "".join(f"<p>{html.escape(p.strip())}</p>" for p in art["paragraphs"] if p.strip())
        paras += f'<p class="ai-note" style="font-size:14px;color:#888">{note}</p>'

        q = (art.get("image_query") or "").strip()
        if src["kind"] == "trend":  # 다른 언론사 사진은 절대 쓰지 않음 → 자료사진 또는 AI 이미지
            person = art.get("person") if isinstance(art.get("person"), dict) else None
            place = art.get("place") if isinstance(art.get("place"), dict) else None
            img_url, img_cap, img_ai = featured_image(art["title"], src["dept"], "", "", art.get("summary", ""),
                                                      False, q, person, place)
        elif src.get("no_photo"):   # 자유 이용 표시가 없는 보도자료: 원문 사진은 쓰지 않고 장소 사진·자료사진·AI 이미지
            place = art.get("place") if isinstance(art.get("place"), dict) else None
            img_url, img_cap, img_ai = featured_image(art["title"], src["dept"], "", "", art.get("summary", ""),
                                                      False, q, None, place)
        else:
            img_url, img_cap, img_ai = featured_image(art["title"], src["dept"], src.get("html", ""),
                                                      src.get("url", "") if src["kind"] == "press" else "",
                                                      art.get("summary", ""), src["limit_key"] == "stage", q)
            if img_url and not img_ai and src.get("photo_caption") and not img_cap.startswith("자료사진"):
                img_cap = src["photo_caption"]
        if not img_url:
            log("  → 이미지가 없어 제외")
            done.append(src["sid"])
            save_state(done)
            continue
        if img_cap.startswith("자료사진"):
            paras += '<p class="photo-note" style="font-size:13px;color:#999">※ 대표 사진은 기사 이해를 돕기 위한 자료사진으로, 기사 내용과 직접 관련이 없습니다.</p>'
        slot = next_slot(recent)
        immediate = slot <= datetime.now(timezone.utc) + timedelta(minutes=2)
        status = ("publish" if immediate else "future") if MODE == "run" else "draft"
        try:
            cat = cat_id(art.get("category") or src.get("hint"))
        except Exception as e:
            log("  카테고리 조회 실패(다음 실행 때 다시):", mask(str(e))[:120])
            continue
        post = {"title": art["title"], "content": paras, "excerpt": art.get("summary", ""),
                "status": status,
                "categories": [cat],
                "tags": tag_ids(art.get("tags", [])),
                "meta": {"pn_source": source_txt, "pn_image_url": img_url, "pn_image_caption": img_cap,
                         "pn_ai_image": "1" if img_ai else ""}}
        if not immediate:
            post["date_gmt"] = slot.strftime("%Y-%m-%dT%H:%M:%S")
        else:
            slot = datetime.now(timezone.utc)
        try:
            res = wp("POST", "posts", json=post)
            label = {"publish": "발행", "future": f"예약({slot.astimezone(KST):%H:%M})", "draft": "임시글"}[status]
            log(f"  ✅ {label}: {res.get('link')}")
            recent.append({"id": res["id"], "title": art["title"], "date": slot, "status": status})
            done.append(src["sid"])
            used[lk] = used.get(lk, 0) + 1
            posted += 1
            if src.get("hot"):
                hot_n = hot_today(1)
        except Exception as e:
            log("  ❌ 올리기 실패:", mask(str(e))[:200])
            if "modsecurity" in str(e).lower():
                # 가비아 보안장치가 이 글의 내용을 막은 것 → 다시 써도 또 막히므로 이 기사는 건너뜀
                # (2026-12-23: 한 기사가 5번 연속 막히면서 작성·이미지 비용만 5번 나갔음)
                log("  가비아 보안장치가 이 글을 막음 → 이 기사는 건너뜀(다시 시도 안 함)")
                done.append(src["sid"])
        save_state(done)
        time.sleep(3)
    save_state(done)
    if posted == 0:
        log(f"  새로 쓸 후보가 없음: 후보 {len(sources)}건 중 {skipped_done}건은 이미 처리한 것")
    log(f"끝. 이번에 올린 기사 {posted}건 / 출처별 {used}")


if __name__ == "__main__":
    try:
        main()
    finally:
        save_run_log()
