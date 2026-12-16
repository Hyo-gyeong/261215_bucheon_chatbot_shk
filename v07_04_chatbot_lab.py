"""사주 도사의 오늘 점메추/저메추 — 부천역 근처 맛집을 사주(오행)로 점지해 주는 챗봇.

흐름: 말투 선택 → 생년월일시 입력 → 사주·오행 계산(코드) → 부족한 기운에 맞는 음식 키워드
      → 카카오 로컬로 부천역 근처 검색 → Groq(실패 시 Gemini)가 도사 말투로
        [사주 풀이] [보충해야 할 기운] [맛집 추천] 순서로 답변
명령어: 다시 / 말투 / 종료  (그 외 입력은 고른 말투로 "그런 선택지는 없다"고 답함)
"""
import os
import random
import re
import math
import shutil
import sys
import time
from datetime import datetime

import pyfiglet
import requests
from dotenv import load_dotenv
from groq import Groq, APIConnectionError, APIStatusError
from lunar_python import Lunar, Solar
from termcolor import colored

os.system("")   # 윈도우 콘솔에서 색상(ANSI) 코드가 보이게 켜는 관용구
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")   # cp949 콘솔에서 못 찍는 글자가 있어도 죽지 않게 함

load_dotenv()  # 이 파일 위치에서 위로 올라가며 .env 를 찾음

GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
AREA = "부천역"       # 검색 기준 지역
RADIUS = 1000         # 검색 반경(m)
MAX_RETRY = 2         # 일시 오류일 때 재시도 최대 횟수
RETRY_SECONDS = 3     # 재시도 사이 기본 대기(초)
MAX_AUTO_WAIT = 60    # 429 인데 이 초 이하로 풀린다면(분당 제한) 한도 소진이 아니라 일시 오류로 봄

# ---- 토큰 절약 설정 (.env 로 바꿀 수 있음)
# gpt-oss·gemini 는 '생각(추론)'에도 토큰을 쓰므로 너무 낮추면 답이 중간에 잘린다.
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "1500"))      # 답변 1회의 출력 토큰 상한 (Groq)
GEMINI_MAX_TOKENS = int(os.getenv("GEMINI_MAX_TOKENS", "3000"))   # Gemini 는 생각 토큰이 커서 더 넉넉히
MAX_HISTORY = 4       # 시스템 프롬프트·첫 질문 뒤에 남길 최근 메시지 수 (넘으면 오래된 것은 요약)
OLD_ANSWER_CHARS = 300   # 지난 답변을 다시 보낼 때 남기는 글자 수

# ---------------------------------------------------------------- 사주 표 데이터
GAN = dict(zip("甲乙丙丁戊己庚辛壬癸", ["갑", "을", "병", "정", "무", "기", "경", "신", "임", "계"]))
ZHI = dict(zip("子丑寅卯辰巳午未申酉戌亥",
               ["자", "축", "인", "묘", "진", "사", "오", "미", "신", "유", "술", "해"]))
ELEMENT = {"木": "목", "火": "화", "土": "토", "金": "금", "水": "수"}

# 오행 → 요일 (목요일=木, 화요일=火, 토요일=土, 금요일=金, 수요일=水)
DAY = {"목": "목요일", "화": "화요일", "토": "토요일", "금": "금요일", "수": "수요일"}
DAY_EN = {"목": "THURSDAY", "화": "TUESDAY", "토": "SATURDAY", "금": "FRIDAY", "수": "WEDNESDAY"}
DAY_COLOR = {"목": "green", "화": "light_red", "토": "yellow", "금": "white", "수": "light_blue"}
DAY_TO_EL = {v: k for k, v in DAY.items()}

# 기운 → (맛 설명, 검색 키워드)
FOOD = {
    "목": ("신맛·푸른 채소", ["샐러드", "쌈밥", "냉면"]),
    "화": ("쓴맛·불맛", ["불고기", "닭갈비", "마라탕"]),
    "토": ("단맛·곡물", ["칼국수", "비빔밥", "죽"]),
    "금": ("매운맛", ["떡볶이", "쭈꾸미", "낙지"]),
    "수": ("짠맛·바다", ["해물탕", "국밥", "횟집"]),
}
FOOD_WORDS = [kw for _, kws in FOOD.values() for kw in kws]

# 말투: (이름, 말투 설명, 명령어가 아닌 입력에 대한 대답들, 상황별 안내 문구)
TONES = {
    "1": ("근엄한 도사", "근엄하고 고풍스러운 도사. '~하노라', '~할지어다' 체를 쓴다.",
          ["허허, 그러한 선택지는 없느니라. 다시, 말투, 종료 중에서 고르거라.",
           "그건 이 도사가 모르는 길이로다. 다시, 말투, 종료 중에서만 말하여라."],
          {"wait": "점괘가 잠시 흐려졌구나. 기다리거라... ({sec}초 뒤 다시 보리라, {n}/{max})",
           "exhausted": "오늘 점괘를 볼 기운(API 키)을 모두 써버렸노라. 내일 다시 오거라.",
           "unavailable": "하늘이 잠시 노했는지 점괘가 보이지 않는구나. 잠시 후 다시 찾아오거라."}),
    "2": ("친근한 할머니", "동네 점집 할머니. 따뜻한 사투리 섞인 반말로 '아이고 우리 강아지~' 하듯 말한다.",
          ["그런 선택지는 없어 이녀석아~ 다시, 말투, 종료 중에서 골라야지~",
           "아이고 이 녀석아, 그런 건 할미도 몰라~ 다시, 말투, 종료만 쓸 수 있단다~"],
          {"wait": "아이고, 잠깐 눈이 침침하네~ 조금만 기다려라잉... ({sec}초 뒤에 다시 볼게, {n}/{max})",
           "exhausted": "아이고 이녀석아, 할미가 오늘 쓸 기운(API 키)을 다 썼단다~ 내일 오렴~",
           "unavailable": "오늘은 영 점괘가 안 보이네~ 이따가 다시 오려무나~"}),
    "3": ("MZ 무당", "신세대 힙한 무당. 'ㄹㅇ', '찐', '~각' 같은 유행어를 가볍게 섞어 쓴다.",
          ["ㄹㅇ 그런 선택지는 없는데? ㅋㅋ 다시, 말투, 종료 중에서만 골라줘~",
           "앗 그건 지원 안 해ㅠ 다시, 말투, 종료 중에 하나만 쳐줘~"],
          {"wait": "앗 잠깐만ㅠ 신내림 로딩 중... {sec}초만 기다려줘~ ({n}/{max})",
           "exhausted": "헐 API 키 다 소진됐어ㅠㅠ 오늘 영업 끝~ 내일 다시 와줘!",
           "unavailable": "지금 신빨이 안 받네ㅠ 좀 이따 다시 와줘~"}),
}

COMMAND_HELP = "  ▶ 다시 = 처음부터 새 사주 보기 | 말투 = 말투만 바꾸기 | 종료 = 끝내기"


# ---------------------------------------------------------------- 1. 입력 (올바른 값이 올 때까지 재질문)
def ask(prompt, check, hint, allow_empty=False):
    """check(값) 이 통과할 때까지 같은 질문을 반복한다."""
    while True:
        v = input(prompt).strip()
        if allow_empty and v == "":
            return None
        try:
            if check(v):
                return v
        except ValueError:
            pass
        print(f"  → 다시 입력해 주세요 ({hint})")


def ask_tone():
    """말투를 1~3 중에서 고를 때까지 묻는다."""
    print("말투를 고르세요:")
    for k, (name, _, _, _) in TONES.items():
        print(f"  {k}. {name}")
    return TONES[ask("번호: ", lambda v: v in TONES, "1, 2, 3 중 하나")]


def ask_birth():
    """생년월일시를 입력받아 (달력종류, y, m, d, hour|None) 반환."""
    print("\n[생년월일시 입력]  ※ 입력한 정보는 저장하지 않습니다.")
    cal = ask("달력 (1 양력 / 2 음력 / 3 음력 윤달): ", lambda v: v in ("1", "2", "3"), "1, 2, 3 중 하나")
    y = int(ask("태어난 해 (예 1999): ", lambda v: 1900 <= int(v) <= 2100, "1900~2100"))
    m = int(ask("태어난 달: ", lambda v: 1 <= int(v) <= 12, "1~12"))
    d = int(ask("태어난 날: ", lambda v: 1 <= int(v) <= 31, "1~31"))
    h = ask("태어난 시 0~23 (모르면 엔터): ", lambda v: 0 <= int(v) <= 23, "0~23 또는 엔터", allow_empty=True)
    return cal, y, m, d, int(h) if h is not None else None


# ---------------------------------------------------------------- 2. 사주 계산 (코드가 한다)
def calc_saju(cal, y, m, d, hour):
    """사주 팔자와 오행 개수를 계산한다. 시를 모르면 시주는 제외."""
    h = 12 if hour is None else hour
    if cal == "1":
        lunar = Solar.fromYmdHms(y, m, d, h, 0, 0).getLunar()
    else:
        lunar = Lunar.fromYmdHms(y, -m if cal == "3" else m, d, h, 0, 0)
    ec = lunar.getEightChar()

    pillars = [("년주", ec.getYear(), ec.getYearWuXing()),
               ("월주", ec.getMonth(), ec.getMonthWuXing()),
               ("일주", ec.getDay(), ec.getDayWuXing())]
    if hour is not None:
        pillars.append(("시주", ec.getTime(), ec.getTimeWuXing()))

    count = {k: 0 for k in ELEMENT.values()}
    for _, _, wx in pillars:
        for ch in wx:
            count[ELEMENT[ch]] += 1

    levels = sorted(set(count.values()))
    lacking = [k for k, v in count.items() if v == levels[0]]                 # 가장 적은 기운(동률이면 모두)
    secondary = [k for k, v in count.items() if len(levels) > 1 and v == levels[1]]   # 그다음으로 적은 기운
    master = ELEMENT[ec.getDayWuXing()[0]]
    return {
        "pillars": [(n, GAN[g[0]] + ZHI[g[1]], g) for n, g, _ in pillars],
        "day_master": f"{GAN[ec.getDayGan()]}({DAY[master]})",
        "count": count,
        "lacking": lacking,
        "secondary": secondary,
    }


def show_saju(s):
    print("\n┌──────── 사주 팔자 ────────┐")
    for name, kr, han in s["pillars"]:
        print(f"  {name}  {kr}  ({han})")
    print(f"  일간  {s['day_master']}")
    print("  요일별 기운")
    for el, n in s["count"].items():
        bar = "■" * n + "□" * max(0, 4 - n)
        print("   " + colored(f"{DAY[el]} {bar} ({n})", DAY_COLOR[el]))
    low = ", ".join(colored(DAY[e], DAY_COLOR[e], attrs=["bold"]) for e in s["lacking"])
    print(f"  부족한 요일  ▶ {low}")
    print("└────────────────────────────┘")


# ---------------------------------------------------------------- 3. 카카오 로컬 검색
def kakao_get(path, params):
    key = os.getenv("KAKAO_REST_API_KEY")
    if not key:
        sys.exit("KAKAO_REST_API_KEY 가 .env 에 없습니다.")
    r = requests.get(f"https://dapi.kakao.com/v2/local/search/{path}.json",
                     headers={"Authorization": f"KakaoAK {key}"}, params=params, timeout=10)
    r.raise_for_status()
    return r.json()["documents"]


def find_candidates(saju):
    """부족한 기운(주)과 그다음 약한 기운(보조)의 음식 키워드로 부천역 근처 음식점 후보를 모은다."""
    center = kakao_get("keyword", {"query": AREA, "size": 1})[0]    # 기준 좌표
    seen, result = set(), []
    plan = [(el, "주") for el in saju["lacking"]] + [(el, "보조") for el in saju["secondary"]]
    for el, kind in plan:
        for kw in FOOD[el][1]:
            docs = kakao_get("keyword", {
                "query": kw, "category_group_code": "FD6",           # FD6 = 음식점
                "x": center["x"], "y": center["y"], "radius": RADIUS,
                "sort": "distance", "size": 5})
            for p in docs[:3]:
                if p["id"] not in seen:
                    seen.add(p["id"])
                    result.append({"name": p["place_name"], "kind": kind, "element": el, "keyword": kw,
                                   "category": p["category_name"].replace("음식점 > ", ""),
                                   "dist": p["distance"],
                                   "addr": p["road_address_name"] or p["address_name"],
                                   "url": p["place_url"]})
    return result


# ---------------------------------------------------------------- 4. LLM (Groq → Gemini, 오류 종류별 처리)
class QuotaExhausted(Exception):
    """일일 한도 등을 모두 써서 당분간 쓸 수 없음 → 재시도하지 않는다."""


class TemporaryError(Exception):
    """일시적인 오류(서버 과부하·네트워크·분당 제한) → 기다렸다 재시도한다."""
    def __init__(self, wait=None):
        super().__init__("temporary")
        self.wait = wait


class ProviderError(Exception):
    """키 오류·모델 이름 오류 등 재시도해도 소용없는 설정 문제."""


class ServiceStop(Exception):
    """모든 AI 의 한도가 소진됨 → 서비스를 멈춘다."""


class LLMUnavailable(Exception):
    """일시 오류가 계속되어 지금은 답을 받을 수 없음."""


def classify(status, retry_after=None):
    """HTTP 상태 코드로 오류 종류를 가른다. 상태 코드가 없으면(네트워크 오류) 일시 오류."""
    if status is None or status >= 500:
        return TemporaryError()
    if status == 429:      # 곧 풀리는 분당 제한이면 일시 오류, 오래 걸리면 한도 소진
        if retry_after is not None and retry_after <= MAX_AUTO_WAIT:
            return TemporaryError(retry_after)
        return QuotaExhausted()
    return ProviderError(f"HTTP {status}")


def parse_seconds(value):
    """'34s', '34.5s', '34' 같은 값을 초(float)로. 알 수 없으면 None."""
    m = re.match(r"\s*([0-9.]+)\s*s?\s*$", str(value or ""))
    return float(m.group(1)) if m else None


def ask_groq(messages):
    client = Groq(api_key=os.getenv("GROQ_API_KEY"), max_retries=0)   # 재시도는 우리가 직접 한다
    try:
        extra = {"reasoning_effort": "low"} if "gpt-oss" in GROQ_MODEL else {}   # 추론 토큰 절약
        res = client.chat.completions.create(model=GROQ_MODEL, messages=messages, temperature=0.8,
                                             max_tokens=MAX_TOKENS, **extra)
    except APIStatusError as e:
        raise classify(e.status_code, parse_seconds(e.response.headers.get("retry-after"))) from e
    except APIConnectionError as e:
        raise TemporaryError() from e
    return res.choices[0].message.content


def ask_gemini(messages):
    key = os.getenv("GEMINI_API_KEY")
    system = "\n".join(m["content"] for m in messages if m["role"] == "system")
    contents = [{"role": "model" if m["role"] == "assistant" else "user",
                 "parts": [{"text": m["content"]}]} for m in messages if m["role"] != "system"]
    try:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
            headers={"x-goog-api-key": key},
            json={"system_instruction": {"parts": [{"text": system}]}, "contents": contents,
                  "generationConfig": {"temperature": 0.8, "maxOutputTokens": GEMINI_MAX_TOKENS}}, timeout=60)
    except requests.RequestException as e:      # 연결 실패·시간 초과
        raise TemporaryError() from e
    if r.status_code >= 400:
        retry = parse_seconds(r.headers.get("Retry-After"))
        if retry is None:                        # 본문에 'retryDelay': '34s' 형태로 오기도 함
            m = re.search(r'"retryDelay"\s*:\s*"([^"]+)"', r.text)
            retry = parse_seconds(m.group(1)) if m else None
        raise classify(r.status_code, retry)
    parts = r.json()["candidates"][0]["content"]["parts"]
    return "".join(p["text"] for p in parts if "text" in p and not p.get("thought"))


def run_with_retry(fn, messages, say):
    """일시 오류면 기다렸다가 최대 MAX_RETRY 번 다시 시도한다. 한도 소진·설정 오류는 바로 올려 보낸다."""
    for attempt in range(MAX_RETRY + 1):
        try:
            return fn(messages)
        except TemporaryError as e:
            if attempt == MAX_RETRY:
                raise
            sec = max(RETRY_SECONDS, math.ceil(e.wait or 0))
            print(colored("  " + say["wait"].format(sec=sec, n=attempt + 1, max=MAX_RETRY), "light_yellow"))
            time.sleep(sec)


def ask_llm(messages, say):
    """Groq → Gemini 순서로 시도한다.
    - 한도 소진: 다시 요청하지 않고 다음 AI 로 넘어가며, 모두 소진이면 ServiceStop
    - 일시 오류: 기다렸다 재시도, 그래도 안 되면 다음 AI 로 넘어가며, 끝까지 안 되면 LLMUnavailable"""
    providers = []
    if os.getenv("GROQ_API_KEY"):
        providers.append(("Groq", ask_groq))
    if os.getenv("GEMINI_API_KEY"):
        providers.append(("Gemini", ask_gemini))
    states = []
    for i, (name, fn) in enumerate(providers):
        try:
            return run_with_retry(fn, messages, say)
        except QuotaExhausted:
            states.append("exhausted")
        except (TemporaryError, ProviderError):
            states.append("unavailable")
        if i + 1 < len(providers):
            print(f"  ({name} 사용 불가 → {providers[i + 1][0]} 로 전환)")
    if providers and all(st == "exhausted" for st in states):
        raise ServiceStop
    raise LLMUnavailable


def trim_history(messages):
    """토큰 절약: 시스템 프롬프트와 첫 질문은 두고, 최근 MAX_HISTORY 개만 남긴다.
    잘려 나가는 오래된 대화는 AI 호출 없이 코드로 한 줄 요약하고, 지난 답변은 앞부분만 남긴다."""
    head, rest = messages[:2], messages[2:]
    dropped, rest = rest[:-MAX_HISTORY], rest[-MAX_HISTORY:]
    if len(rest) > 1:      # 마지막(새 요청)을 뺀 지난 답변은 길이를 줄인다
        rest = [dict(m, content=m["content"][:OLD_ANSWER_CHARS] + "…")
                if m["role"] == "assistant" and len(m["content"]) > OLD_ANSWER_CHARS else m
                for m in rest[:-1]] + rest[-1:]
    if dropped:
        note = f"(앞선 대화 {len(dropped)}개는 토큰 절약을 위해 생략했다. 추천한 가게는 그대로 유지한다.)"
        head = head + [{"role": "user", "content": note}]
    return head + rest


# ---------------------------------------------------------------- 5. 출력 꾸미기
def tidy(text):
    """모델이 항목·링크를 한 줄에 붙여 써도 읽기 좋게 줄을 나눈다."""
    text = text.replace("**", "").replace("`", "")
    text = re.sub(r"(?<![가-힣])(목|화|토|금|수)(?=(?:의)? ?기운)",           # '금의 기운' → '금요일의 기운'
                  lambda m: DAY[m.group(1)], text)
    text = re.sub(r"(?:지도\s*(?:링크)?\s*[:：]?\s*)?(https?://\S+)", r"\n지도: \1", text)   # 링크는 항상 새 줄
    text = re.sub(r"\s*(\[(?:사주 풀이|보충해야 할 기운|맛집 추천)\])\s*", r"\n\n\1\n", text)   # 항목 제목은 따로
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def colorize(text, cands):
    """요일(오행별 색), 가게 이름·음식 이름, 항목 제목에 색을 입힌다."""
    names = sorted({re.escape(c["name"]) for c in cands}, key=len, reverse=True)
    pattern = re.compile("|".join([
        "(?P<head>\\[(?:사주 풀이|보충해야 할 기운|맛집 추천)\\])",
        "(?P<store>" + "|".join(names) + ")",
        "(?P<day>" + "|".join(DAY.values()) + ")",
        "(?P<food>" + "|".join(sorted(FOOD_WORDS, key=len, reverse=True)) + ")",
    ]))

    def paint(m):
        s = m.group(0)
        if m.lastgroup == "head":
            return colored(s, "light_cyan", attrs=["bold"])
        if m.lastgroup == "store":
            return colored(s, "black", "on_light_yellow", attrs=["bold"])
        if m.lastgroup == "day":
            return colored(s, DAY_COLOR[DAY_TO_EL[s]], attrs=["bold"])
        return colored(s, "light_magenta", attrs=["bold"])      # 음식 이름

    return pattern.sub(paint, text)


def banner(saju):
    """사주 풀이가 시작되기 전, 기대감을 높이는 큰 글자."""
    print()
    print(colored(pyfiglet.figlet_format("SAJU", font="slant"), "light_cyan", attrs=["bold"]))
    print(colored("  오늘 그대에게 필요한 요일은...", "light_yellow"))
    print_side_by_side(saju["lacking"])


def print_side_by_side(elements, gap=4):
    """부족한 요일의 영문 큰 글자를 가로로 나란히 출력한다. 터미널 폭을 넘으면 다음 줄로 넘긴다."""
    width = shutil.get_terminal_size((100, 20)).columns
    arts = []
    for el in elements:
        lines = pyfiglet.figlet_format(DAY_EN[el], font="small").rstrip("\n").split("\n")
        w = max(len(l) for l in lines)
        arts.append((el, [l.ljust(w) for l in lines], w))

    rows, row, used = [], [], 0
    for item in arts:
        if row and used + gap + item[2] > width:      # 한 줄에 다 안 들어가면 줄바꿈
            rows.append(row)
            row, used = [], 0
        row.append(item)
        used += item[2] + (gap if len(row) > 1 else 0)
    rows.append(row)

    for row in rows:
        for i in range(max(len(a[1]) for a in row)):
            print((" " * gap).join(colored(a[1][i] if i < len(a[1]) else " " * a[2], DAY_COLOR[a[0]], attrs=["bold"])
                                   for a in row))
        print()


# ---------------------------------------------------------------- 6. 프롬프트
def build_system(tone_desc, saju, meal, cands):
    pillars = ", ".join(f"{n} {kr}" for n, kr, _ in saju["pillars"])
    counts = ", ".join(f"{DAY[k]}{v}" for k, v in saju["count"].items())
    low = saju["lacking"]
    taste = " / ".join(f"{DAY[e]}: {FOOD[e][0]}" for e in low)
    lines = "\n".join(f"- [{c['kind']}:{DAY[c['element']]}] {c['name']} | {c['category']} | 검색어 {c['keyword']} "
                      f"| {c['dist']}m | {c['addr']} | {c['url']}" for c in cands)
    return f"""너는 사주 도사다. 말투: {tone_desc}
이 말투를 끝까지 유지하고, 실제 사람이 말하듯 자연스럽고 유연하게 쓴다.
마크다운 기호(**, #, 표)와 이모지는 쓰지 않는다.

[요일 표기 규칙] 오행은 반드시 요일 이름으로만 부른다: 목=목요일, 화=화요일, 토=토요일, 금=금요일, 수=수요일.
'목은', '금은', '화가' 처럼 한 글자로 부르면 어색하므로 쓰지 않는다. 예: '금요일 기운이 부족해', '목요일은 넘치는 편이야'.

[사용자 사주] {pillars} / 일간 {saju['day_master']} / 요일별 기운 개수 {counts}
[부족한 요일] {', '.join(DAY[e] for e in low)} → 보충하는 맛: {taste}
[오늘] {meal} 메뉴 추천, 지역은 {AREA} 근처

[후보 가게] ([주]=부족한 요일 보충, [보조]=그다음으로 약한 요일 | 이름 | 분류 | 검색어 | 거리 | 주소 | 지도링크)
{lines}

답변은 항상 아래 3개 항목을 이 순서로, 항목 사이에 빈 줄을 넣어 쓴다.
[사주 풀이]
먼저 요일별 기운 상태를 요일마다 한 줄씩 줄을 바꿔 풀이한다(예: '화요일은 불이 활활이라 열정 넘쳐'). 그다음 한두 문장으로 오늘의 총평을 말한다. 일간의 성격도 한 번 언급해 몰입감을 준다.
[보충해야 할 기운]
부족한 요일마다 한 줄씩 줄을 바꿔, 그 요일 기운을 채우는 맛·음식을 말한다.
[맛집 추천]
가게이름 (거리)
추천 이유 한 문장
지도: 링크

규칙:
1. 추천은 반드시 위 [후보 가게] 안에서, 한 곳만 한다. 목록에 없는 가게·주소·거리는 지어내지 마라. 메뉴·맛·가격 같은 세부 정보도 분류와 검색어로 알 수 있는 범위만 말한다.
2. 지도 링크는 반드시 별도의 줄에 쓴다.
3. '사주는 재미용' 같은 면책 문구는 쓰지 않는다(프로그램이 따로 안내한다).
4. 짧게 답한다. 항목마다 요일당 한 줄, 맛집 추천은 한 곳·이유 한 문장, 전체 600자 안팎으로 쓰고 같은 말을 반복하지 않는다."""


# ---------------------------------------------------------------- 7. 실행
def show_result(answer, saju, cands, with_banner):
    if with_banner:
        banner(saju)
    print(colorize(tidy(answer), cands))
    print("\n※ 재미로 보는 사주 풀이이며 실제와 다를 수 있어요.")
    print(COMMAND_HELP)


def run_session():
    """사주 한 번 보는 세션. 'restart' / 'exit' / 'stop'(API 한도 소진) 반환."""
    tone = ask_tone()
    say = tone[3]

    while True:   # 날짜가 실제로 없는 날이면(예: 2월 30일) 다시 입력
        try:
            saju = calc_saju(*ask_birth())
            break
        except (EOFError, KeyboardInterrupt):
            raise                       # 입력 종료·Ctrl+C 는 그대로 종료
        except Exception as e:
            print(f"  → 존재하지 않는 날짜입니다. 다시 입력해 주세요 ({e})")
    show_saju(saju)

    meal = "점심" if datetime.now().hour < 15 else "저녁"      # 15시 전 점심, 이후 저녁
    print(f"\n지금은 {meal} 시간 → {AREA} 근처에서 찾는 중...")
    try:
        cands = find_candidates(saju)
    except requests.RequestException as e:
        sys.exit(f"카카오 검색 실패: {e}")
    if not cands:
        sys.exit("근처에서 후보를 찾지 못했습니다.")

    first_ask = {"role": "user", "content": f"오늘 {meal} 메뉴를 점지해줘"}
    messages = [{"role": "system", "content": build_system(tone[1], saju, meal, cands)}, first_ask]
    print(f"후보 {len(cands)}곳 확보. 도사가 점괘를 보는 중...")
    try:
        answer = ask_llm(messages, say)
    except ServiceStop:                  # 모든 AI 한도 소진 → 다시 요청하지 않고 멈춤
        print(colored("\n" + say["exhausted"], "light_red", attrs=["bold"]))
        return "stop"
    except LLMUnavailable:               # 일시 오류가 계속됨
        print(colored("\n" + say["unavailable"], "light_red", attrs=["bold"]))
        return "exit"
    show_result(answer, saju, cands, with_banner=True)

    while True:
        q = input("\n나: ").strip()
        if not q:
            continue
        if q == "종료":
            return "exit"
        if q == "다시":
            return "restart"
        if q == "말투":
            tone = ask_tone()
            say = tone[3]
            messages = [{"role": "system", "content": build_system(tone[1], saju, meal, cands)}, first_ask,
                        {"role": "assistant", "content": answer},
                        {"role": "user", "content": "말투가 바뀌었어. 같은 가게를 새 말투로 처음부터 다시 말해줘."}]
            messages = trim_history(messages)
            try:
                answer = ask_llm(messages, say)
            except ServiceStop:
                print(colored("\n" + say["exhausted"], "light_red", attrs=["bold"]))
                return "stop"
            except LLMUnavailable:
                print(colored(say["unavailable"], "light_red"))
                continue
            show_result(answer, saju, cands, with_banner=False)
            continue
        print(colored(random.choice(tone[2]), "light_yellow"))     # 명령어가 아닌 입력은 말투대로 거절


def main():
    print("★ 사주 도사의 오늘 점메추/저메추 (부천역 근처)")
    print("※ 재미로 보는 서비스입니다. 실제 사주·운세와 다를 수 있어요.\n")
    try:
        result = run_session()
        while result == "restart":
            print("\n" + "=" * 40 + "\n처음부터 다시 시작합니다.\n")
            result = run_session()
    except (EOFError, KeyboardInterrupt):
        print()
        result = "exit"
    if result == "exit":
        print("복 많이 받으시게나.")        # 'stop' 은 한도 소진 안내만 보여 주고 조용히 끝냄


if __name__ == "__main__":
    main()
