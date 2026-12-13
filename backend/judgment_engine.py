"""Python local intent & content judgment engine.

Supports:
1. Built-in zero-dependency Korean parser (works offline immediately)
2. Local Ollama LLM (free, offline, http://localhost:11434)
3. Google Gemini API (free tier, gemini-3.5-flash)
"""

from __future__ import annotations

import base64
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from typing import Any

INTENT_LABELS = {
    "schedule": "일정 등록",
    "memo": "메모 · 회의록",
    "email": "메일 초안",
    "expense": "지출 · 데이터 기록",
    "multi_action": "복합 작업",
    "question": "질문 · 확인",
    "app_launch": "앱 실행",
    "web_open": "웹사이트 열기",
    "web_search": "웹 · 유튜브 검색",
    "timer": "타이머 · 알람",
    "query_history": "내 기록 조회",
    "pc_control": "PC 제어",
    "screen_vision": "화면 인식",
}

MIN_TIMER_SECONDS = 1
MAX_TIMER_SECONDS = 24 * 60 * 60

# Spoken app names -> allowlist keys of backend.desktop_actions.ALLOWED_APPS.
# Longer / more specific names first so "파일 탐색기" wins over partial matches.
APP_NAME_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"(메모장|노트패드|notepad)", "notepad"),
    (r"(계산기|calculator|calc)", "calc"),
    (r"(파일\s*탐색기|탐색기|내\s*pc|explorer)", "explorer"),
    (r"(크롬|chrome)", "chrome"),
    (r"(엣지|edge)", "edge"),
    (r"(vs\s*code|비주얼\s*스튜디오\s*코드|코드\s*에디터|vscode)", "code"),
    (r"(터미널|명령\s*프롬프트|파워\s*쉘|파워셸|terminal)", "terminal"),
    (r"(작업\s*관리자|task\s*manager|taskmgr)", "taskmgr"),
    (r"(그림판|mspaint|paint)", "paint"),
    (r"(엑셀|excel)", "excel"),
    (r"(워드|ms\s*word|word)", "word"),
    (r"(파워\s*포인트|피피티|ppt|powerpoint)", "powerpoint"),
    (r"(카카오\s*톡|카톡|kakaotalk)", "kakaotalk"),
    (r"(디스코드|discord)", "discord"),
    (r"(스포티파이|spotify)", "spotify"),
)
APP_LABELS = {
    "notepad": "메모장",
    "calc": "계산기",
    "explorer": "파일 탐색기",
    "chrome": "크롬",
    "edge": "엣지",
    "code": "VS Code",
    "terminal": "터미널",
    "taskmgr": "작업 관리자",
    "paint": "그림판",
    "excel": "엑셀",
    "word": "워드",
    "powerpoint": "파워포인트",
    "kakaotalk": "카카오톡",
    "discord": "디스코드",
    "spotify": "스포티파이",
}
SEARCH_ENGINE_LABELS = {"google": "Google", "youtube": "YouTube", "naver": "네이버"}

# Spoken site names -> backend.desktop_actions.ALLOWED_SITES keys. Specific names first
# ("구글 캘린더" before "구글"); "구글 크롬" stays an app launch, not the Google homepage.
SITE_NAME_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"(구글\s*캘린더|google\s*calendar)", "calendar"),
    (r"(지메일|g\s*메일|gmail|구글\s*메일)", "gmail"),
    (r"(유튜브|youtube)", "youtube"),
    (r"(네이버|naver)", "naver"),
    (r"(깃허브|깃헙|github)", "github"),
    (r"(노션|notion)", "notion"),
    (r"(챗\s*gpt|챗\s*지피티|chat\s*gpt)", "chatgpt"),
    (r"(구글(?!\s*크롬)|google(?!\s*chrome))", "google"),
)
SITE_OPEN_VERB = r"(열어|실행|켜|띄워|들어가|접속)"

FALLBACK_REPLY = "죄송해요, 다시 말씀해 주세요."

_NATIVE_NUMBERS = {
    "한": 1, "두": 2, "세": 3, "네": 4, "다섯": 5, "여섯": 6, "일곱": 7, "여덟": 8, "아홉": 9, "열": 10,
    "스무": 20, "삼십": 30, "사십": 40, "오십": 50, "십": 10, "이십": 20,
}
_NUM = r"(\d+|열|스무|삼십|사십|오십|이십|십|다섯|여섯|일곱|여덟|아홉|한|두|세|네)"


def _to_number(token: str) -> int:
    return int(token) if token.isdigit() else _NATIVE_NUMBERS.get(token, 0)


def parse_korean_duration(text: str) -> int:
    """Parse a spoken Korean duration into seconds ("1시간 반" -> 5400, "30초" -> 30).

    Returns 0 when no duration is present. Range checks (1s ~ 24h) are the caller's job
    so an out-of-range request can be answered instead of silently ignored.
    """
    src = text or ""
    total = 0
    found = False

    hm = re.search(_NUM + r"\s*시간(?:\s*(반))?", src)
    if hm:
        total += _to_number(hm.group(1)) * 3600 + (1800 if hm.group(2) else 0)
        found = True
    mm = re.search(_NUM + r"\s*분(?:\s*(반))?", src)
    if mm:
        total += _to_number(mm.group(1)) * 60 + (30 if mm.group(2) else 0)
        found = True
    sm = re.search(_NUM + r"\s*초", src)
    if sm:
        total += _to_number(sm.group(1))
        found = True
    return total if found else 0


def format_duration_ko(seconds: int) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h}시간")
    if m:
        parts.append(f"{m}분")
    if s or not parts:
        parts.append(f"{s}초")
    return " ".join(parts)


def _detect_app(text: str) -> str | None:
    if not re.search(r"(열어|실행|켜\s*줘|켜$|켜|띄워|시작해)", text):
        return None
    lowered = text.lower()
    for pattern, key in APP_NAME_PATTERNS:
        if re.search(pattern, lowered):
            return key
    return None


def _detect_search(text: str) -> tuple[str, str] | None:
    lowered = text.lower()
    engine = None
    if re.search(r"(유튜브|youtube)", lowered):
        engine = "youtube"
    elif re.search(r"(네이버|naver)", lowered):
        engine = "naver"
    elif re.search(r"(구글|google)", lowered):
        engine = "google"
    has_verb = bool(re.search(r"(검색|찾아\s*봐|찾아\s*줘|틀어\s*줘)", text))
    if not has_verb or (engine is None and not re.search(r"검색", text)):
        return None
    query = re.sub(r"(유튜브|youtube|네이버|naver|구글|google)\s*(에서|으로|로)?", " ", text, flags=re.I)
    query = re.sub(r"(검색\s*(좀)?\s*(해\s*줘|해\s*봐|해|하기)?|찾아\s*(봐|줘)|틀어\s*줘)", " ", query)
    query = re.sub(r"^\s*(열어서|켜서|들어가서|접속해서)\s*", " ", query)  # "유튜브 열어서 X 검색해줘"
    query = re.sub(r"(에\s*대해|좀|\s+을|\s+를)\s*$", " ", query.strip())
    query = re.sub(r"\s+", " ", query).strip(" ,.?!")
    if not query:
        return None
    return engine or "google", query


def _detect_site_open(text: str) -> str | None:
    """"유튜브 켜줘" / "네이버 열어줘" -> allowlisted site key. Search requests are handled first."""
    if not re.search(SITE_OPEN_VERB, text):
        return None
    lowered = text.lower()
    for pattern, key in SITE_NAME_PATTERNS:
        if re.search(pattern, lowered):
            return key
    return None


def _detect_query(text: str, amount: int | None) -> dict[str, str] | None:
    if amount is not None:
        return None
    if re.search(r"(기록해|적어|추가해|저장해|남겨|등록해|만들어)", text):
        return None
    if not re.search(r"(얼마|합계|총|보여|알려|조회|확인|목록|몇\s*건|뭐였|뭐\s*있|리스트)", text):
        return None
    if re.search(r"(지출|가계부|쓴\s*돈|소비|썼)", text):
        target = "expenses"
    elif re.search(r"(메모|노트|회의록)", text):
        target = "notes"
    elif re.search(r"(기록|히스토리|이력|대화|명령)", text):
        target = "history"
    else:
        return None
    if re.search(r"오늘", text):
        period = "today"
    elif re.search(r"(이번\s*주|금주|주간|일주일)", text):
        period = "week"
    elif re.search(r"(이번\s*달|이달|월간|한\s*달)", text):
        period = "month"
    else:
        period = "all"
    return {"target": target, "period": period}


def _detect_timer(text: str) -> int | None:
    explicit = bool(re.search(r"(타이머|알람)", text))
    if not explicit:
        if not re.search(r"(뒤에|후에|있다가|지나면)", text):
            return None
        # "30분 후에 회의 잡아줘" is still a calendar request, not a countdown.
        if re.search(r"(일정|잡아|예약|캘린더|미팅|회의)", text):
            return None
    seconds = parse_korean_duration(text)
    return seconds if seconds > 0 else None


# Spoken PC commands -> backend.pc_control commands. First match wins, so specific phrases
# ("창 닫아") come before generic ones; folder names need "폴더" so "바탕화면 보여줘" stays show_desktop.
PC_COMMAND_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"(화면|컴퓨터|pc|피시)\s*(을|를)?\s*(잠가|잠궈|잠금|잠그)", "lock_screen"),
    (r"(닫은\s*탭|방금\s*닫은\s*탭|탭\s*(복구|되살려|다시\s*열어))", "reopen_tab"),
    (r"(탭\s*(을|를)?\s*(닫아|닫기|닫어|꺼\s*줘))", "close_tab"),
    (r"(새\s*탭|탭\s*(열어|추가))", "new_tab"),
    (r"(다음\s*탭|오른쪽\s*탭)", "next_tab"),
    (r"(이전\s*탭|왼쪽\s*탭)", "prev_tab"),
    (r"(창|윈도우|프로그램|이거|현재\s*창)\s*(을|를)?\s*(닫아|닫기|닫어|꺼\s*줘|종료)", "close_window"),
    (r"(최소화|창\s*내려)", "minimize_window"),
    (r"(최대화|창\s*키워|전체\s*화면)", "maximize_window"),
    (r"(왼쪽\s*(반|분할|정렬|으로\s*붙여))", "snap_left"),
    (r"(오른쪽\s*(반|분할|정렬|으로\s*붙여))", "snap_right"),
    (r"(창\s*(을|를)?\s*(전환|바꿔|넘겨)|다른\s*창|이전\s*창)", "switch_window"),
    (r"(바탕\s*화면|데스크톱)\s*(으로|을|를)?\s*(보여|가|이동|띄워)", "show_desktop"),
    (r"(스크린\s*샷|화면\s*캡처|캡처\s*해)", "screenshot"),
    (r"(뒤로\s*가|이전\s*페이지)", "browser_back"),
    (r"(앞으로\s*가|다음\s*페이지)", "browser_forward"),
    (r"(새로\s*고침|리프레시|다시\s*불러)", "refresh"),
    (r"(전체\s*선택|모두\s*선택)", "select_all"),
    (r"(붙여\s*넣|페이스트)", "paste"),
    (r"(복사\s*해|복사\s*좀|카피\s*해)", "copy"),
    (r"(실행\s*취소|되돌려|방금\s*거\s*취소)", "undo"),
    (r"(엔터\s*(쳐|눌러|입력))", "press_enter"),
    (r"(음소거|소리\s*(꺼|끄|없애)|뮤트)", "volume_mute"),
    (r"(볼륨|소리|음량)\s*(을|를|좀)?\s*(올려|키워|크게|높여|업)", "volume_up"),
    (r"(볼륨|소리|음량)\s*(을|를|좀)?\s*(내려|줄여|작게|낮춰|다운)", "volume_down"),
    (r"(다음\s*(곡|노래|트랙|영상)|넘겨\s*줘)", "media_next"),
    (r"(이전\s*(곡|노래|트랙|영상)|앞\s*(곡|노래))", "media_prev"),
    (r"(일시\s*정지|노래\s*(멈춰|꺼)|음악\s*(멈춰|꺼)|다시\s*재생|재생해)", "media_play_pause"),
    (r"(위로\s*(스크롤|올려)|스크롤\s*(을)?\s*(위로|올려))", "scroll_up"),
    (r"(아래로\s*(스크롤|내려)|스크롤\s*(을)?\s*(아래로|내려))", "scroll_down"),
)
PC_FOLDER_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"(다운로드|다운\s*받은)", "downloads"),
    (r"(문서|도큐먼트)", "documents"),
    (r"(바탕\s*화면|데스크톱)", "desktop"),
)
PC_TYPE_TEXT = re.compile(r"^[\"'“‘]?(.+?)[\"'”’]?\s*(이)?라고\s*(?:입력|타이핑|타자|써|쳐)")


def _detect_pc_command(text: str) -> tuple[str, dict[str, str]] | None:
    typed = PC_TYPE_TEXT.search(text.strip())
    if typed and typed.group(1).strip():
        body = typed.group(1).strip()
        # "이라고" follows a final consonant; after a vowel the 이 belongs to the word ("아이라고").
        if typed.group(2) and _eul_reul(body) == "를":
            body += "이"
        return "type_text", {"text": body}
    lowered = text.lower()
    if re.search(r"폴더", text) and re.search(SITE_OPEN_VERB, text):
        for pattern, folder in PC_FOLDER_PATTERNS:
            if re.search(pattern, text):
                return "open_folder", {"folder": folder}
    if re.search(r"(타이머|알람)", text):
        return None
    for pattern, command in PC_COMMAND_PATTERNS:
        if re.search(pattern, lowered):
            return command, {}
    return None


def judge_pc_command(text: str, urgency: str = "normal") -> dict[str, Any] | None:
    """Korean PC control phrase -> one ``pc_control`` action, else None.

    Confirm-tier commands get a question as reply_text; the overlay asks it and waits
    for a spoken "예" before running anything.
    """
    from backend.pc_control import ALLOWED_FOLDERS, COMMAND_LABELS, needs_confirmation

    found = _detect_pc_command(text)
    if not found:
        return None
    command, extra = found
    label = COMMAND_LABELS[command]
    if command == "open_folder":
        label = f"{ALLOWED_FOLDERS[extra['folder']][0]} 폴더 열기"
    confirm = needs_confirmation(command)
    if command == "type_text":
        reply = f"'{extra['text']}'{_eul_reul(extra['text'])} 지금 창에 입력할까요? 네 또는 취소라고 말씀해 주세요."
    elif confirm:
        reply = f"{label}{_eul_reul(label)} 실행할까요? 네 또는 취소라고 말씀해 주세요."
    else:
        reply = f"네, {label}."
    action = {
        "id": f"act_pc_{int(time.time() * 1000)}",
        "type": "pc_control",
        "plugin": "PC 제어",
        "title": label,
        "detail": "음성 승인 후 실행합니다" if confirm else "안전한 명령이라 바로 실행합니다",
        "payload": {"command": command, "confirm": confirm, **extra},
    }
    return _command_result(
        text, "pc_control", [action], f"PC 제어 요청('{label}')이 감지되었습니다.", reply, urgency
    )


# ---------------------------------------------------------------------------
# Screen vision (plan PR 2): "지금 화면 뭐야?" / "설정 버튼 눌러줘"
# The parser only decides *that* the screen is needed; the overlay grabs the screen and
# asks Gemini at execution time. Clicking always waits for a spoken "예".
# ---------------------------------------------------------------------------

VISION_CLICK_VERB = r"(클릭|눌러|누르|선택해\s*줘)"
VISION_DESCRIBE_SUBJECT = r"((?<!바탕)(?<!바탕\s)화면|스크린|에러|오류)"
VISION_DESCRIBE_VERB = r"(뭐|무슨|어떤|설명|읽어|요약|알려|해석)"
# gemini-2.5-flash is closed to new API keys ("no longer available to new users", 2026-12).
GEMINI_MODEL = "gemini-3.5-flash"
VISION_MODEL = GEMINI_MODEL
# Free-tier quota is counted per model. gemini-2.5-flash-lite answers 404 to new keys too.
VISION_FALLBACK_MODELS = (VISION_MODEL, "gemini-3.5-flash-lite")
VISION_TIMEOUT_SECONDS = 30
VISION_OLLAMA_TIMEOUT_SECONDS = 60  # local image inference, including loading the model
VISION_QUOTA_MESSAGE = "Gemini 무료 사용 한도에 도달했어요. 잠시 후 다시 시도하거나 Ollama를 켜 주세요."
VISION_OLLAMA_FAILED_MESSAGE = "Gemini 무료 사용 한도에 도달했고 Ollama도 답하지 못했어요. 잠시 후 다시 시도해 주세요."
VISION_CLICK_QUOTA_MESSAGE = "Gemini 무료 사용 한도에 도달해서 클릭할 곳을 찾지 못했어요. 잠시 후 다시 시도해 주세요."


def _detect_vision(text: str) -> tuple[str, str] | None:
    """("click", target) / ("describe", question) / None."""
    if re.search(VISION_CLICK_VERB, text):
        target = re.sub(r"^\s*(이\s*)?(화면\s*(에서|의|에)|저기\s*(에서|에|의)?|여기\s*(에서|에|의)?)\s*", "", text)
        target = re.sub(r"\s*(을|를)?\s*(좀\s*)?" + VISION_CLICK_VERB + r".*$", "", target)
        target = target.strip(" ,.?!'\"")
        return ("click", target) if target else None
    if re.search(VISION_DESCRIBE_SUBJECT, text) and re.search(VISION_DESCRIBE_VERB, text):
        return "describe", text.strip()
    return None


def judge_vision_command(text: str, urgency: str = "normal") -> dict[str, Any] | None:
    found = _detect_vision(text)
    if not found:
        return None
    kind, value = found
    now_ms = int(time.time() * 1000)
    if kind == "click":
        action = {
            "id": f"act_vision_{now_ms}",
            "type": "vision_click",
            "plugin": "화면 클릭",
            "title": f"화면에서 '{value}' 클릭",
            "detail": "화면에서 위치를 찾은 뒤 음성 승인을 받고 클릭합니다",
            "payload": {"target": value},
        }
        reply = f"화면에서 {value}{_eul_reul(value)} 찾아볼게요."
    else:
        action = {
            "id": f"act_vision_{now_ms}",
            "type": "vision_describe",
            "plugin": "화면 설명",
            "title": "지금 화면 설명",
            "detail": "현재 화면을 캡처해 읽기 전용으로 설명합니다",
            "payload": {"question": value},
        }
        reply = "화면을 확인해 볼게요."
    return _command_result(text, "screen_vision", [action], "화면 인식 요청이 감지되었습니다.", reply, urgency)


def _gemini_vision(
    image: bytes, mime: str, prompt: str, api_key: str, *, json_mode: bool, urlopen: Any, ollama_model: str | None
) -> str:
    """Try each Gemini model; when the free quota is used up, a running Ollama answers instead.

    ``ollama_model=None`` never uses Ollama.
    """
    if not (api_key or "").strip():
        raise ValueError("화면 인식은 설정에서 Gemini API 키를 넣어야 쓸 수 있어요.")
    image_b64 = base64.b64encode(image).decode("ascii")
    config: dict[str, Any] = {"temperature": 0.1, "thinkingConfig": {"thinkingLevel": "minimal"}}
    if json_mode:
        config["responseMimeType"] = "application/json"
    body = json.dumps(
        {
            "contents": [{"parts": [
                {"inline_data": {"mime_type": mime, "data": image_b64}},
                {"text": prompt},
            ]}],
            "generationConfig": config,
        }
    ).encode("utf-8")
    errors: list[urllib.error.HTTPError] = []
    for model in VISION_FALLBACK_MODELS:
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            data=body,
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key.strip()},
            method="POST",
        )
        try:
            with urlopen(req, timeout=VISION_TIMEOUT_SECONDS) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data["candidates"][0]["content"]["parts"][0]["text"]
        except urllib.error.HTTPError as exc:
            if exc.code not in (404, 429):
                raise
            errors.append(exc)
    if all(exc.code == 404 for exc in errors):  # not a quota problem
        raise errors[-1]
    if ollama_model is None:
        raise RuntimeError(VISION_CLICK_QUOTA_MESSAGE) from errors[-1]
    if is_ollama_available():
        try:
            return _ollama_vision(image_b64, prompt, ollama_model, urlopen=urlopen)
        except Exception as exc:  # e.g. too slow, the model is not installed or cannot read images
            raise RuntimeError(VISION_OLLAMA_FAILED_MESSAGE) from exc
    raise RuntimeError(VISION_QUOTA_MESSAGE) from errors[-1]


def _ollama_vision(image_b64: str, prompt: str, model: str, *, urlopen: Any) -> str:
    payload = {"model": model, "prompt": prompt, "images": [image_b64], "stream": False}
    req = urllib.request.Request(
        "http://127.0.0.1:11434/api/generate",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=VISION_OLLAMA_TIMEOUT_SECONDS) as resp:
        return json.loads(resp.read().decode("utf-8"))["response"]


def describe_screen(
    image: bytes, api_key: str, question: str = "", *, mime: str = "image/jpeg", urlopen: Any = None,
    ollama_model: str = "gemma3",
) -> str:
    """Read-only: a short spoken Korean answer about the screenshot."""
    prompt = (
        "이 이미지는 사용자의 현재 PC 화면이다. 한국어로 3문장 이내, 소리 내어 읽기 좋게 답하라. "
        "에러가 보이면 원인과 해결 방법을 짧게 설명하라. 비밀번호·카드번호 같은 민감한 값은 읽지 마라.\n"
        f"사용자 질문: {question or '지금 화면이 뭐야?'}"
    )
    text = _gemini_vision(
        image, mime, prompt, api_key, json_mode=False, urlopen=urlopen or urllib.request.urlopen, ollama_model=ollama_model
    )
    return text.strip()


def locate_on_screen(
    image: bytes, api_key: str, target: str, *, mime: str = "image/jpeg", urlopen: Any = None
) -> dict[str, Any]:
    """Find ``target`` on the screenshot: {"found", "x", "y" (0..1000, x = left->right), "label"}.

    Gemini only: gemma3 names the right button but points at the wrong place, so the spoken
    confirmation would approve a wrong click.
    """
    prompt = (
        "이 이미지는 사용자의 PC 화면이다. 사용자가 클릭하려는 대상을 찾아라.\n"
        f"대상: {target}\n"
        '순수 JSON만 반환: {"found": true|false, "x": 0~1000, "y": 0~1000, "label": "화면에 보이는 이름"}. '
        "x는 왼쪽 0 → 오른쪽 1000, y는 위 0 → 아래 1000으로 정규화한 대상의 중심점이다. "
        "확실하지 않으면 found를 false로 하라."
    )
    raw = _gemini_vision(
        image, mime, prompt, api_key, json_mode=True, urlopen=urlopen or urllib.request.urlopen, ollama_model=None
    )
    try:
        parsed = json.loads(raw)
        x, y = float(parsed.get("x")), float(parsed.get("y"))
    except (TypeError, ValueError, AttributeError):
        return {"found": False, "label": target}
    if not parsed.get("found") or not (0 <= x <= 1000 and 0 <= y <= 1000):
        return {"found": False, "label": target}
    return {"found": True, "x": x, "y": y, "label": str(parsed.get("label") or target)[:40]}


def _eul_reul(word: str) -> str:
    """Korean object particle: 유튜브를 / 깃허브를 / 챗GPT를 (Latin tail -> 를)."""
    last = word[-1:] if word else ""
    if "가" <= last <= "힣":
        return "을" if (ord(last) - 0xAC00) % 28 else "를"
    return "를"


def _command_result(
    text: str,
    intent: str,
    actions: list[dict[str, Any]],
    reason: str,
    reply_text: str,
    urgency: str,
) -> dict[str, Any]:
    return {
        "engine": "local-python",
        "transcript": text,
        "intent": intent,
        "intentLabel": INTENT_LABELS[intent],
        "urgency": urgency,
        "urgencyLabel": URGENCY_LABELS[urgency],
        "confidence": 0.92 if actions else 0.7,
        "summary": " + ".join(f"[{a['plugin']}] {a['title']}" for a in actions) if actions else text[:48],
        "reasoning": reason,
        "reply_text": reply_text,
        "actions": actions,
        "timestamp": datetime.now().isoformat(),
    }


def judge_desktop_command(text: str, urgency: str = "normal") -> dict[str, Any] | None:
    """Detect a single PC command (app / search / history query / timer), else None.

    These are exclusive, imperative commands; anything else falls through to the
    original schedule/memo/email/expense rules so multi_action behaviour is unchanged.
    """
    now_ms = int(time.time() * 1000)
    amount = parse_korean_amount(text)

    # A spoken search query wins ("유튜브에서 로파이 틀어줘"); otherwise a bare site name plus
    # an open verb ("유튜브 켜줘", "크롬으로 네이버 열어줘") opens the allowlisted homepage.
    search = _detect_search(text)
    site = None if search else _detect_site_open(text)
    if site:
        from backend.desktop_actions import ALLOWED_SITES

        label, url = ALLOWED_SITES[site]
        action = {
            "id": f"act_site_{now_ms}",
            "type": "web_open",
            "plugin": "웹사이트 열기",
            "title": f"{label} 열기",
            "detail": "허용 목록에 있는 사이트만 브라우저로 엽니다",
            "payload": {"site": site, "url": url},
        }
        return _command_result(
            text, "web_open", [action],
            f"웹사이트 열기 요청('{label}')이 감지되었습니다.",
            f"네, {label}{_eul_reul(label)} 열어드릴게요.", urgency,
        )

    app = _detect_app(text)
    if app:
        label = APP_LABELS[app]
        action = {
            "id": f"act_app_{now_ms}",
            "type": "app_launch",
            "plugin": "Windows 앱 실행",
            "title": f"{label} 실행",
            "detail": "허용 목록에 있는 앱만 실행합니다",
            "payload": {"app": app},
        }
        return _command_result(
            text, "app_launch", [action],
            f"앱 실행 요청('{label}')이 감지되어 허용 목록 기반 실행을 준비했습니다.",
            f"네, {label}{_eul_reul(label)} 실행할게요.", urgency,
        )

    if search:
        engine, query = search
        from backend.desktop_actions import build_search_url

        action = {
            "id": f"act_search_{now_ms}",
            "type": "web_search",
            "plugin": f"{SEARCH_ENGINE_LABELS[engine]} 검색",
            "title": f"{SEARCH_ENGINE_LABELS[engine]}에서 '{query}' 검색",
            "detail": "브라우저 새 탭으로 검색 결과를 엽니다",
            "payload": {"engine": engine, "query": query, "url": build_search_url(query, engine)},
        }
        return _command_result(
            text, "web_search", [action],
            f"{SEARCH_ENGINE_LABELS[engine]} 검색 요청이 감지되었습니다.",
            f"네, {SEARCH_ENGINE_LABELS[engine]}에서 {query}{_eul_reul(query)} 검색해 드릴게요.", urgency,
        )

    query_req = _detect_query(text, amount)
    if query_req:
        target_label = {"expenses": "지출", "notes": "메모", "history": "판단 기록"}[query_req["target"]]
        period_label = {"today": "오늘", "week": "이번 주", "month": "이번 달", "all": "전체"}[query_req["period"]]
        keyword = ""
        if query_req["target"] in ("notes", "history"):
            km = re.search(r"([가-힣A-Za-z0-9]+)\s*(관련|에\s*대한|들어간)", text)
            keyword = km.group(1) if km else ""
        action = {
            "id": f"act_query_{now_ms}",
            "type": "query_history",
            "plugin": "로컬 기록 조회",
            "title": f"{period_label} {target_label} 조회",
            "detail": "이 PC에 저장된 기록에서 찾아봅니다",
            "payload": {**query_req, "keyword": keyword},
        }
        return _command_result(
            text, "query_history", [action],
            f"{period_label} {target_label} 조회 요청이 감지되었습니다.",
            f"{period_label} {target_label}{_eul_reul(target_label)} 찾아볼게요.", urgency,
        )

    seconds = _detect_timer(text)
    if seconds is not None:
        label_text = re.sub(_NUM + r"\s*(시간|분|초)(\s*반)?", " ", text)
        label_text = re.sub(
            r"(타이머|알람|뒤에|후에|있다가|지나면|맞춰\s*줘|맞춰|설정해\s*줘|설정|해\s*줘|켜\s*줘|울려\s*줘|알려\s*줘|에|좀)",
            " ", label_text,
        )
        label = re.sub(r"\s+", " ", label_text).strip(" ,.?!") or "타이머"
        if not MIN_TIMER_SECONDS <= seconds <= MAX_TIMER_SECONDS:
            return _command_result(
                text, "timer", [],
                "타이머 요청이지만 시간이 1초~24시간 범위를 벗어났습니다.",
                "타이머는 1초부터 24시간까지 설정할 수 있어요. 예: \"10분 타이머 맞춰줘\"", urgency,
            )
        pretty = format_duration_ko(seconds)
        action = {
            "id": f"act_timer_{now_ms}",
            "type": "timer_set",
            "plugin": "로컬 타이머",
            "title": f"{pretty} 타이머" + (f" ({label})" if label != "타이머" else ""),
            "detail": "시간이 되면 알림과 음성으로 알려드립니다",
            "payload": {"seconds": seconds, "label": label},
        }
        return _command_result(
            text, "timer", [action],
            f"타이머 요청({pretty})이 감지되었습니다.",
            f"네, {pretty} 타이머를 맞출게요.", urgency,
        )

    return None

URGENCY_LABELS = {
    "high": "긴급",
    "medium": "우선",
    "normal": "보통",
}


def parse_korean_datetime(text: str, base_dt: datetime | None = None) -> dict[str, Any]:
    target = (base_dt or datetime.now()).replace(second=0, microsecond=0)
    matched_date = False
    matched_time = False

    if re.search(r"모레", text):
        target += timedelta(days=2)
        matched_date = True
    elif re.search(r"내일", text):
        target += timedelta(days=1)
        matched_date = True
    elif re.search(r"오늘", text):
        matched_date = True
    elif re.search(r"다음\s*주", text):
        target += timedelta(days=7)
        matched_date = True

    md = re.search(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일", text)
    if md:
        month, day = int(md.group(1)), int(md.group(2))
        try:
            target = target.replace(month=month, day=day)
            matched_date = True
        except ValueError:
            pass

    tm = re.search(r"(오전|오후|저녁|아침|밤)?\s*(\d{1,2})\s*시(?:\s*(\d{1,2})\s*분|\s*(반))?", text)
    if tm:
        meridiem = tm.group(1) or ""
        hour = int(tm.group(2))
        minute = 30 if tm.group(4) == "반" else (int(tm.group(3)) if tm.group(3) else 0)
        if re.search(r"(오후|저녁|밤)", meridiem) and hour < 12:
            hour += 12
        elif re.search(r"(오전|아침)", meridiem) and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            target = target.replace(hour=hour, minute=minute)
            matched_time = True
    elif matched_date:
        target = target.replace(hour=10, minute=0)

    return {
        "matched": matched_date or matched_time,
        "isoLocal": target.strftime("%Y-%m-%dT%H:%M:00"),
        "display": target.strftime("%Y.%m.%d %H:%M"),
    }


def parse_korean_amount(text: str) -> int | None:
    mc = re.search(r"(\d+)\s*만\s*(?:(\d+)\s*천)?\s*원", text)
    if mc:
        return int(mc.group(1)) * 10000 + (int(mc.group(2)) * 1000 if mc.group(2) else 0)

    co = re.search(r"(\d+)\s*천\s*원", text)
    if co:
        return int(co.group(1)) * 1000

    pl = re.search(r"(\d[\d,]*)\s*원", text)
    if pl:
        return int(pl.group(1).replace(",", ""))

    return None


# ---------------------------------------------------------------------------
# Multi-turn follow-ups ("방금 회의 4시로 바꿔줘", "2만원으로 수정해줘")
# ---------------------------------------------------------------------------

FOLLOWUP_PATTERN = r"(바꿔|변경|수정|옮겨|고쳐)"
CONTEXT_TEXT_LIMIT = 200
CONTEXT_MAX_TURNS = 4

_DATE_PATTERN = r"(모레|내일|오늘|다음\s*주|\d{1,2}\s*월\s*\d{1,2}\s*일)"
_TIME_PATTERN = r"(오전|오후|저녁|아침|밤)?\s*(\d{1,2})\s*시(?!간)(?:\s*(\d{1,2})\s*분|\s*(반))?"


def _last_action(context: list[dict[str, Any]] | None, action_type: str) -> dict[str, Any] | None:
    """The given action from the most recent turn only (never older turns)."""
    if not context:
        return None
    last = context[-1] if isinstance(context[-1], dict) else {}
    for action in last.get("actions") or []:
        if isinstance(action, dict) and action.get("type") == action_type:
            return action
    return None


def _shift_datetime(prev_iso: str, text: str, base_dt: datetime | None) -> datetime | None:
    """Apply only the date/time parts spoken in ``text`` to the previous event time."""
    try:
        prev = datetime.fromisoformat(prev_iso)
    except (TypeError, ValueError):
        return None
    has_date = bool(re.search(_DATE_PATTERN, text))
    tm = re.search(_TIME_PATTERN, text)
    if not has_date and not tm:
        return None

    target = prev
    if has_date:
        parsed = datetime.fromisoformat(parse_korean_datetime(text, base_dt)["isoLocal"])
        target = target.replace(year=parsed.year, month=parsed.month, day=parsed.day)
    if tm:
        meridiem = tm.group(1) or ""
        hour = int(tm.group(2))
        minute = 30 if tm.group(4) == "반" else (int(tm.group(3)) if tm.group(3) else 0)
        if re.search(r"(오후|저녁|밤)", meridiem) and hour < 12:
            hour += 12
        elif re.search(r"(오전|아침)", meridiem) and hour == 12:
            hour = 0
        elif not meridiem and prev.hour >= 12 and hour < 12:
            hour += 12  # "4시로 바꿔줘" after "오후 3시" keeps the afternoon
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        target = target.replace(hour=hour, minute=minute)
    return target


def judge_followup(
    text: str,
    context: list[dict[str, Any]] | None,
    base_dt: datetime | None = None,
    urgency: str = "normal",
) -> dict[str, Any] | None:
    """Edit the previous turn's calendar event time or expense amount, else None."""
    if not context or not re.search(FOLLOWUP_PATTERN, text):
        return None
    now_ms = int(time.time() * 1000)

    prev_cal = _last_action(context, "calendar_create")
    if prev_cal:
        payload = prev_cal.get("payload") or {}
        new_dt = _shift_datetime(payload.get("datetime") or "", text, base_dt)
        if new_dt is not None:
            title = payload.get("title") or prev_cal.get("title") or "새 일정"
            display = new_dt.strftime("%Y.%m.%d %H:%M")
            action = {
                "id": f"act_cal_{now_ms}",
                "type": "calendar_create",
                "plugin": prev_cal.get("plugin") or "Google Calendar / 로컬 .ics",
                "title": title,
                "detail": display,
                "payload": {
                    "title": title,
                    "datetime": new_dt.strftime("%Y-%m-%dT%H:%M:00"),
                    "description": payload.get("description") or text,
                    "previousDatetime": payload.get("datetime"),
                },
            }
            return _command_result(
                text, "schedule", [action],
                f"직전 일정 '{title}'의 시간을 {display}(으)로 바꾸는 후속 지시로 판단했습니다.",
                f"'{title}' 일정을 {display}(으)로 바꿨어요. 아래 카드에서 확인 후 실행해 주세요.",
                urgency,
            )

    prev_sheet = _last_action(context, "sheet_append")
    if prev_sheet:
        amount = parse_korean_amount(text)
        if amount is not None:
            payload = prev_sheet.get("payload") or {}
            action = {
                "id": f"act_sheet_{now_ms}",
                "type": "sheet_append",
                "plugin": prev_sheet.get("plugin") or "로컬 CSV / Google Sheets",
                "title": f"{amount:,}원 기록",
                "detail": "data/logs/expenses.csv에 누적 기록",
                "payload": {
                    "date": payload.get("date") or datetime.now().strftime("%Y-%m-%d"),
                    "category": payload.get("category") or "일반",
                    "amount": amount,
                    "memo": payload.get("memo") or text,
                    "previousAmount": payload.get("amount"),
                },
            }
            return _command_result(
                text, "expense", [action],
                f"직전 지출 기록의 금액을 {amount:,}원으로 바꾸는 후속 지시로 판단했습니다.",
                f"지출 금액을 {amount:,}원으로 고쳤어요. 아래 카드에서 확인 후 실행해 주세요.",
                urgency,
            )
    return None


def judge_locally(
    transcript: str,
    base_dt: datetime | None = None,
    context: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    text = (transcript or "").strip()
    actions: list[dict[str, Any]] = []
    reasons: list[str] = []

    if re.search(r"(긴급|급해|당장|바로|장애|오류|중요|마감|빨리)", text):
        urgency = "high"
    elif re.search(r"(오늘\s*안|잊지\s*말|꼭|확인해)", text):
        urgency = "medium"
    else:
        urgency = "normal"

    command = judge_desktop_command(text, urgency)
    if command is not None:
        return command

    followup = judge_followup(text, context, base_dt, urgency)
    if followup is not None:
        return followup

    date_info = parse_korean_datetime(text, base_dt)
    amount = parse_korean_amount(text)

    is_schedule = bool(
        re.search(r"(일정|미팅|회의\s*잡|약속|예약|리마인더|캘린더|만나|잡아줘|등록해)", text)
        or (date_info["matched"] and re.search(r"(시|회의|미팅|병원|점심|저녁|출장|발표)", text))
    )
    is_memo = bool(re.search(r"(회의록|메모|정리해|요약해|기록해|템플릿|문서|아이디어)", text))
    is_email = bool(re.search(r"(메일|이메일|답장|회신|발송|보내줘)", text))
    is_expense = amount is not None or bool(
        re.search(r"(지출|결제|가계부|비용|영수증|시트|매출|정산)", text)
    )

    now_ms = int(time.time() * 1000)

    if is_schedule:
        clean_title = re.sub(r"(오늘|내일|모레|다음\s*주)", "", text)
        clean_title = re.sub(r"(\d{1,2}\s*월\s*\d{1,2}\s*일)", "", clean_title)
        clean_title = re.sub(
            r"(오전|오후|저녁|아침|밤)?\s*\d{1,2}\s*시(\s*\d{1,2}\s*분|\s*반)?",
            "",
            clean_title,
        )
        clean_title = re.sub(
            r"(에|쯤|으로|일정|캘린더|등록해줘|잡아줘|추가해줘|잡아야\s*해|그리고.*$)",
            "",
            clean_title,
        ).strip() or "새 일정"

        actions.append(
            {
                "id": f"act_cal_{now_ms}",
                "type": "calendar_create",
                "plugin": "Google Calendar / 로컬 .ics",
                "title": clean_title[:40],
                "detail": date_info["display"],
                "payload": {
                    "title": clean_title[:40],
                    "datetime": date_info["isoLocal"],
                    "description": text,
                },
            }
        )
        reasons.append(f"시간/일정 표현({date_info['display']})이 감지되어 일정 등록 및 로컬 .ics 저장을 제안했습니다.")

    if is_memo:
        doc_title = (
            "음성 회의록 정리"
            if "회의록" in text
            else ("아이디어 메모" if "아이디어" in text else "음성 메모 정리")
        )
        actions.append(
            {
                "id": f"act_doc_{now_ms + 1}",
                "type": "doc_create",
                "plugin": "로컬 Markdown / Docs",
                "title": doc_title,
                "detail": "data/notes/ 폴더에 마크다운 파일로 즉시 저장",
                "payload": {
                    "title": doc_title,
                    "content": text,
                    "createdAt": date_info["display"],
                },
            }
        )
        reasons.append("기록·문서화 의도가 감지되어 로컬 마크다운 문서 저장을 구성했습니다.")

    if is_email:
        rm = re.search(r"([가-힣a-zA-Z0-9._-]+)(?:님|팀장|대리|과장|대표)?에게", text)
        recipient = rm.group(1) if rm else "수신자 미지정"
        actions.append(
            {
                "id": f"act_mail_{now_ms + 2}",
                "type": "email_draft",
                "plugin": "Gmail",
                "title": f"{recipient} 앞 메일 초안",
                "detail": "Gmail 작성 화면으로 초안 열기",
                "payload": {
                    "to": "",
                    "subject": f"[비서 초안] {text[:28]}",
                    "body": f"안녕하세요,\n\n{text}\n\n확인 부탁드립니다.",
                },
            }
        )
        reasons.append("메일 발송/답장 요청이 감지되어 Gmail 초안 생성을 준비했습니다.")

    if is_expense:
        category = (
            "식비"
            if re.search(r"(커피|식사|점심|저녁|밥)", text)
            else ("교통비" if re.search(r"(택시|교통|버스|지하철)", text) else "일반")
        )
        actions.append(
            {
                "id": f"act_sheet_{now_ms + 3}",
                "type": "sheet_append",
                "plugin": "로컬 CSV / Google Sheets",
                "title": f"{amount:,}원 기록" if amount is not None else "데이터 행 기록",
                "detail": "data/logs/expenses.csv에 누적 기록",
                "payload": {
                    "date": date_info["isoLocal"][:10],
                    "category": category,
                    "amount": amount if amount is not None else 0,
                    "memo": text,
                },
            }
        )
        if amount is not None:
            reasons.append(f"금액({amount:,}원)과 기록 의도가 감지되어 로컬 CSV 시트 기록을 제안했습니다.")
        else:
            reasons.append("데이터 기록 의도가 감지되어 로컬 CSV 시트 기록을 제안했습니다.")

    if len(actions) > 1:
        intent = "multi_action"
    elif is_schedule:
        intent = "schedule"
    elif is_memo:
        intent = "memo"
    elif is_email:
        intent = "email"
    elif is_expense:
        intent = "expense"
    else:
        intent = "question"
        reasons.append("특정 외부 도구 실행보다는 일반 질문·확인 발화로 판단했습니다.")

    confidence = min(0.96, 0.84 + len(actions) * 0.04) if actions else 0.78
    summary = (
        " + ".join(f"[{a['plugin']}] {a['title']}" for a in actions)
        if actions
        else f'일반 발화 분석: "{text[:48]}"'
    )
    reply_text = (
        f"{', '.join(a['title'] for a in actions)} 작업을 준비했어요. 아래 카드에서 확인하고 실행해 주세요."
        if actions
        else FALLBACK_REPLY
    )

    return {
        "engine": "local-python",
        "transcript": text,
        "intent": intent,
        "intentLabel": INTENT_LABELS[intent],
        "urgency": urgency,
        "urgencyLabel": URGENCY_LABELS[urgency],
        "confidence": confidence,
        "summary": summary,
        "reasoning": " ".join(reasons),
        "reply_text": reply_text,
        "actions": actions,
        "timestamp": datetime.now().isoformat(),
    }


def is_ollama_available(ollama_url: str = "http://127.0.0.1:11434") -> bool:
    try:
        req = urllib.request.Request(f"{ollama_url.rstrip('/')}/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=1.2) as resp:
            return resp.status == 200
    except Exception:
        return False


def _normalize_llm_result(parsed: dict[str, Any], transcript: str, engine_name: str) -> dict[str, Any]:
    intent = parsed.get("intent", "question")
    urgency = parsed.get("urgency", "normal")
    now_ms = int(time.time() * 1000)
    raw_actions = parsed.get("actions") if isinstance(parsed.get("actions"), list) else []
    actions = [
        {
            "id": f"act_{engine_name}_{now_ms}_{idx}",
            "type": a.get("type", "doc_create"),
            "plugin": a.get("plugin", "Assistant Action"),
            "title": a.get("title", "작업 실행"),
            "detail": a.get("detail", ""),
            "payload": a.get("payload", {}),
        }
        for idx, a in enumerate(raw_actions)
        # PC control / screen actions only come from the deterministic Korean parser, never an LLM.
        if isinstance(a, dict) and a.get("type") not in ("pc_control", "vision_click", "vision_describe")
    ]
    return {
        "engine": engine_name,
        "transcript": transcript,
        "intent": intent,
        "intentLabel": INTENT_LABELS.get(intent, intent),
        "urgency": urgency,
        "urgencyLabel": URGENCY_LABELS.get(urgency, urgency),
        "confidence": float(parsed.get("confidence", 0.9)),
        "summary": parsed.get("summary") or transcript,
        "reasoning": parsed.get("reasoning") or f"{engine_name} 모델이 발화를 분석했습니다.",
        "reply_text": parsed.get("reply_text") or "분석을 완료했습니다.",
        "actions": actions,
        "timestamp": datetime.now().isoformat(),
    }


def _trim(value: Any, limit: int = CONTEXT_TEXT_LIMIT) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_context_block(context: list[dict[str, Any]] | None) -> str:
    """Render the last turns (max 4, each field trimmed to 200 chars) for an LLM prompt."""
    if not context:
        return ""
    lines = ["[최근 대화 기록] (오래된 순)"]
    for idx, turn in enumerate(context[-CONTEXT_MAX_TURNS:], start=1):
        if not isinstance(turn, dict):
            continue
        actions = [
            f"{a.get('type')}:{_trim(a.get('title'), 60)}"
            + (f" @{a['payload'].get('datetime')}" if isinstance(a.get("payload"), dict) and a["payload"].get("datetime") else "")
            + (f" {a['payload'].get('amount')}원" if isinstance(a.get("payload"), dict) and a["payload"].get("amount") else "")
            for a in (turn.get("actions") or [])
            if isinstance(a, dict)
        ]
        lines.append(
            f"{idx}. 사용자: \"{_trim(turn.get('transcript'))}\" / 의도: {turn.get('intent', '')} / "
            f"요약: {_trim(turn.get('summary'))} / 응답: {_trim(turn.get('reply_text'))}"
            + (f" / 액션: {', '.join(actions)}" if actions else "")
        )
    lines.append(
        "현재 발화가 '방금 거', '시간 바꿔줘', '금액 수정해줘' 같은 후속 지시라면 "
        "최근 대화 기록의 대상/제목을 이어받아 JSON을 생성하라."
    )
    return "\n".join(lines) + "\n"


_DEEP_REASONING_RE = re.compile(r"(분석|비교|설계|아키텍처|코드|전략|정리해서|자세히|깊게|계획\s*세워)")


def choose_gemini_thinking_level(transcript: str) -> str:
    """Dual-LLM routing: fast 'minimal' for spoken commands, 'low' for analytical queries."""
    text = (transcript or "").strip()
    if len(text) >= 80 or _DEEP_REASONING_RE.search(text):
        return "low"
    return "minimal"


def _build_llm_prompt(
    transcript: str,
    context: list[dict[str, Any]] | None = None,
    persona: str | None = None,
) -> str:
    from backend.personas import persona_prompt_prefix

    tone = f"{persona_prompt_prefix(persona)}\n" if persona else ""
    return (
        "당신은 한국어 음성 비서의 내용 판단 엔진입니다.\n"
        + tone
        + format_context_block(context)
        + "참고: 이 비서는 Windows PC 제어(창 닫기/최대화/분할, 화면 잠금, 볼륨/미디어, 탭, 복사/붙여넣기, 화면 클릭)를 지원합니다. "
        "PC 제어 표현이 애매하면 지원 불가라고 단정하지 말고 명확한 명령 예시를 안내하세요.\n"
        + "아래 발화를 분석해 순수 JSON 객체만 반환하세요.\n"
        '필드: intent("schedule"|"memo"|"email"|"expense"|"multi_action"|"question"'
        '|"app_launch"|"web_open"|"web_search"|"timer"|"query_history"), '
        'urgency("high"|"medium"|"normal"), confidence(0~1), summary, reasoning, reply_text, '
        'actions([{type:"calendar_create"|"doc_create"|"email_draft"|"sheet_append"'
        '|"app_launch"|"web_open"|"web_search"|"timer_set"|"query_history", plugin, title, detail, payload}]).\n'
        'payload 형식: app_launch {app: notepad|calc|explorer|chrome|edge|code|terminal|taskmgr|paint|excel|word|powerpoint|kakaotalk|discord|spotify}, '
        'web_open {site: youtube|naver|google|gmail|calendar|github|notion|chatgpt} (검색어가 없을 때만), '
        'web_search {engine: google|youtube|naver, query}, timer_set {seconds, label}, '
        'query_history {target: expenses|notes|history, period: today|week|month|all, keyword}.\n'
        f"현재 시각: {datetime.now().isoformat()}\n"
        f'사용자 발화: "{transcript}"'
    )


def judge_with_ollama(
    transcript: str,
    model: str = "gemma3",
    ollama_url: str = "http://127.0.0.1:11434",
    context: list[dict[str, Any]] | None = None,
    persona: str | None = None,
) -> dict[str, Any]:
    body = json.dumps(
        {
            "model": model,
            "prompt": _build_llm_prompt(transcript, context, persona=persona),
            "format": "json",
            "stream": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{ollama_url.rstrip('/')}/api/generate",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    parsed = json.loads(data.get("response", "{}"))
    return _normalize_llm_result(parsed, transcript, f"ollama:{model}")


def judge_with_gemini(
    transcript: str,
    api_key: str,
    context: list[dict[str, Any]] | None = None,
    persona: str | None = None,
) -> dict[str, Any]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    thinking_level = choose_gemini_thinking_level(transcript)
    body = json.dumps(
        {
            "contents": [{"parts": [{"text": _build_llm_prompt(transcript, context, persona=persona)}]}],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
                "thinkingConfig": {"thinkingLevel": thinking_level},
            },
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "x-goog-api-key": (api_key or "").strip()},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    raw = data["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(raw)
    return _normalize_llm_result(parsed, transcript, GEMINI_MODEL)


def judge_utterance(
    transcript: str,
    *,
    engine: str = "auto",
    gemini_api_key: str = "",
    ollama_model: str = "gemma3",
    ollama_url: str = "http://127.0.0.1:11434",
    context: list[dict[str, Any]] | None = None,
    persona: str | None = None,
) -> dict[str, Any]:
    """``context``: recent turns oldest -> newest (LocalStorage.get_recent_context()).

    None or [] keeps the original single-turn behaviour.
    """
    cleaned = (transcript or "").strip()
    if not cleaned:
        raise ValueError("분석할 발화 내용이 비어 있습니다.")

    # Deterministic on every engine, never LLM-generated. "클릭/눌러" wins over PC phrases
    # so "다음 버튼 눌러줘" is a screen click, not "next track".
    pc_command = judge_vision_command(cleaned) or judge_pc_command(cleaned)
    if pc_command is not None:
        return pc_command

    if engine == "gemini" or (engine == "auto" and gemini_api_key):
        try:
            return judge_with_gemini(cleaned, gemini_api_key, context=context, persona=persona)
        except Exception as exc:
            fb = judge_locally(cleaned, context=context)
            fb["reasoning"] += f" (Gemini 호출 실패로 로컬 엔진 사용: {exc})"
            return fb

    if engine == "ollama":
        try:
            return judge_with_ollama(
                cleaned, model=ollama_model, ollama_url=ollama_url, context=context, persona=persona
            )
        except Exception as exc:
            fb = judge_locally(cleaned, context=context)
            fb["reasoning"] += f" (Ollama 호출 실패로 로컬 엔진 사용: {exc})"
            return fb

    return judge_locally(cleaned, context=context)