import json
import logging
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime
from threading import Lock
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from flask import Flask, request, abort
import speech_recognition as sr

from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    Configuration,
    ApiClient,
    MessagingApi,
    MessagingApiBlob,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import (
    MessageEvent,
    TextMessageContent,
    AudioMessageContent,
    MemberJoinedEvent,
)

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("velvet_auth_bot")

CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET")
UPSTASH_REDIS_REST_URL = (os.getenv("UPSTASH_REDIS_REST_URL") or "").strip()
UPSTASH_REDIS_REST_TOKEN = (os.getenv("UPSTASH_REDIS_REST_TOKEN") or "").strip()

if not CHANNEL_ACCESS_TOKEN or not CHANNEL_SECRET:
    raise ValueError("LINE_CHANNEL_ACCESS_TOKEN과 LINE_CHANNEL_SECRET 환경 변수를 설정해주세요.")

app = Flask(__name__)
configuration = Configuration(access_token=CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(CHANNEL_SECRET)

KST = ZoneInfo("Asia/Seoul")

PROFILE_STORE_PATH = "/tmp/velvet_user_profiles.json"
REDIS_PROFILE_KEY = "velvet:auth:profiles"
FALLBACK_MATCH_WINDOW_SEC = 1800
profile_lock = Lock()

redis_client = None
if UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN:
    try:
        from upstash_redis import Redis
        redis_client = Redis(url=UPSTASH_REDIS_REST_URL, token=UPSTASH_REDIS_REST_TOKEN)
        logger.info("[STORAGE] Upstash Redis connected for auth profiles")
    except Exception as e:
        logger.warning("[STORAGE] Redis init failed, falling back to /tmp JSON: %s", e)

MSG_1 = (
    "1)\n"
    "👙 {입장 전 인증} 🌊\n\n"
    "*아래 내용을 복붙 후 작성해주세요.\n\n"
    "닉네임(2글자, 초성X) -\n"
    "성별(여/남) -\n"
    "나이 -\n"
    "방 경험 (유/무) -\n"
    "((유를 선택하셨을 시 경험했던 방 임티 -\n"
    "성향(돔/섭/스위치/바닐라) -\n"
    "초대자 이름 -\n"
    "본인 라디 -"
)

MSG_2 = (
    "👙{성별 & 나이 인증} 🌊\n\n"
    "┈┈┈┈┈┈┈┈┈┈┈\n\n"
    "1. 성별 인증\n\n"
    "아래 멘트를 음성메시지로 녹음해 주세요.\n\n"
    "(( 안녕하세요 + (닉네임) 입니다. ))\n\n"
    "2. 나이 인증 (토스)\n\n"
    "토스 → 설정 → 내 정보에서 생년월일이 보이도록 캡처 후 인증방에 전송해 주세요.\n\n"
    "📌 유의사항\n\n"
    "* 현재 시간이 보이도록 캡처해 주세요.\n"
    "* 생년월일 외 개인정보는 반드시 가려주세요.\n\n"
    "┈┈┈┈┈┈┈┈┈┈┈\n\n"
    "원활한 방 운영을 위해 협조 부탁드립니다. 👙"
)

MSG_3 = (
    "👙 {인증 완료} 🌊\n\n"
    "- 관리자가 전달하는 닉으로 변경\n"
    "- 프본 (본인사진)으로 프사 변경\n"
    "- 완료 후 관리자 태그 후 완료 통보\n\n"
    "관리자에게 확인을 받은 후 안내를 따라주세요.\n\n"
    "• 프사에 꼭 얼굴이 나오지 않아도 됩니다.\n"
    "• Ai 사진은 금지합니다.\n"
    "• 도용은 즉시 강퇴입니다."
)

MSG_4 = (
    "지금 현재 인증이 어려우신 것 같습니다.!\n"
    "관리자 호출 후 문의 부탁드립니다.🫶"
)

MSG_VOICE_RETRY = (
    "음성 인증이 확인되지 않았습니다. 🎙️\n\n"
    "아래 멘트 예시를 참고해 음성메시지로 다시 녹음해 주세요.\n\n"
    "(( 안녕하세요 + (닉네임) 입니다. ))"
)

MSG_TENDENCY_RETRY = (
    "성향 항목이 누락되었거나 올바르지 않습니다. 🙏\n"
    "아래 4가지 중 하나로 정확히 작성해 인증 1 양식을 다시 보내주세요.\n\n"
    "• 돔 (s) / 섭 (m) / 스위치 (sw) / 바닐라 (v)"
)

MANUAL_REPLIES = {
    "1)": MSG_1,
    "2)": MSG_2,
    "3)": MSG_3,
    "4)": MSG_4,
}

GENDER_EMOJI_MAP = {
    "여": "👙",
    "남": "🏐",
}

TENDENCY_SYMBOL_MAP = {
    "돔": "𝒮",
    "섭": "ℳ",
    "바닐라": "𝒱",
    "스위치": "𝒮𝒲",
}

# 위첨자 숫자 변환 (⁰¹²³⁴⁵⁶⁷⁸⁹)
SUPERSCRIPT_DIGIT_MAP = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")


def load_profiles() -> dict:
    if redis_client is not None:
        try:
            raw = redis_client.get(REDIS_PROFILE_KEY)
            if raw:
                data = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(data, dict):
                    return data
        except Exception as e:
            logger.warning("[PROFILE] redis load failed: %s", e)

    if not os.path.exists(PROFILE_STORE_PATH):
        return {}
    try:
        with open(PROFILE_STORE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_profiles(profiles: dict):
    if redis_client is not None:
        try:
            redis_client.set(REDIS_PROFILE_KEY, json.dumps(profiles, ensure_ascii=False))
        except Exception as e:
            logger.warning("[PROFILE] redis save failed: %s", e)

    try:
        with open(PROFILE_STORE_PATH, "w", encoding="utf-8") as f:
            json.dump(profiles, f, ensure_ascii=False)
    except Exception as e:
        logger.warning("[PROFILE] failed to persist profiles: %s", e)


user_profiles = load_profiles()


def set_user_profile(user_id: str | None, chat_id: str | None, profile: dict):
    now_ts = time.time()
    enriched = {
        **profile,
        "user_id": user_id or "",
        "chat_id": chat_id or "",
        "saved_at": now_ts,
    }
    key = user_id if user_id else f"anon_{chat_id or 'default'}_{int(now_ts * 1000)}"
    with profile_lock:
        latest = load_profiles()
        user_profiles.clear()
        user_profiles.update(latest)
        user_profiles[key] = enriched
        save_profiles(user_profiles)


def get_user_profile(user_id: str | None, chat_id: str | None = None) -> tuple[str | None, dict | None]:
    now_ts = time.time()
    with profile_lock:
        latest = load_profiles()
        user_profiles.clear()
        user_profiles.update(latest)

        if user_id and user_id in user_profiles and isinstance(user_profiles[user_id], dict):
            return user_id, user_profiles[user_id]

        if chat_id:
            recent_room_profiles = [
                (k, v)
                for k, v in user_profiles.items()
                if isinstance(v, dict)
                and v.get("chat_id") == chat_id
                and (now_ts - float(v.get("saved_at", 0))) <= FALLBACK_MATCH_WINDOW_SEC
            ]
            if len(recent_room_profiles) == 1:
                return recent_room_profiles[0]

    return None, None


def clear_user_profile(storage_key: str | None):
    if not storage_key:
        return
    with profile_lock:
        latest = load_profiles()
        user_profiles.clear()
        user_profiles.update(latest)
        if storage_key in user_profiles:
            del user_profiles[storage_key]
            save_profiles(user_profiles)


def to_superscript_digits(text: str) -> str:
    return text.translate(SUPERSCRIPT_DIGIT_MAP)


def is_valid_hangul_two_chars(nickname: str) -> bool:
    return bool(re.match(r"^[가-힣]{2}$", nickname))


def normalize_year2(raw_year: str) -> str | None:
    """
    4자리 연도(2008) -> 뒤 2자리('08')
    '살'/'세' 포함 -> 무조건 한국 나이로 계산
    00~11 (또는 '년생' 명시) -> 그대로 년생('00'~'11')
    그 외 숫자 -> 한국 나이로 계산해 2자리 년생 변환 (예: 17 -> 10, 22 -> 05)
    """
    raw_clean = (raw_year or "").strip()
    digits = re.sub(r"[^\d]", "", raw_clean)
    if not digits:
        return None

    cur_year = datetime.now(KST).year

    if len(digits) == 4 and (digits.startswith("19") or digits.startswith("20")):
        return digits[-2:]

    if len(digits) in (1, 2):
        val = int(digits)

        if "살" in raw_clean or "세" in raw_clean:
            birth_year = cur_year - val + 1
            return str(birth_year)[-2:]

        if len(digits) == 2 and "년생" in raw_clean:
            return digits

        if 0 <= val <= 11:
            return f"{val:02d}"

        birth_year = cur_year - val + 1
        return str(birth_year)[-2:]

    return None


def normalize_gender(raw_gender: str) -> str | None:
    cleaned = re.sub(r"[^가-힣]", "", raw_gender or "")
    if cleaned in ("여", "여자", "여성"):
        return "여"
    if cleaned in ("남", "남자", "남성"):
        return "남"
    return None


def normalize_tendency(raw_tendency: str) -> str | None:
    cleaned = re.sub(r"[^가-힣a-zA-Z]", "", raw_tendency or "").lower()
    if not cleaned:
        return None
    if cleaned in ("돔", "dom", "d", "s") or "돔" in cleaned:
        return "돔"
    if cleaned in ("섭", "sub", "m") or "섭" in cleaned:
        return "섭"
    if cleaned in ("스위치", "스위", "sw", "switch") or "스위치" in cleaned:
        return "스위치"
    if cleaned in ("바닐라", "바닐", "v", "vanilla") or "바닐라" in cleaned:
        return "바닐라"
    return None


def build_nickname(nickname: str, gender: str, year2: str, tendency: str) -> str:
    symbol = TENDENCY_SYMBOL_MAP[tendency]
    emoji = GENDER_EMOJI_MAP[gender]
    return f"{symbol}•{nickname}{to_superscript_digits(year2)}{emoji}"


def _extract_field_value(line: str) -> str:
    cleaned = re.sub(r"^[•·*>\s]+", "", line).strip()
    if "-" in cleaned:
        return cleaned.split("-", 1)[1].strip()
    if ":" in cleaned:
        return cleaned.split(":", 1)[1].strip()
    if "：" in cleaned:
        return cleaned.split("：", 1)[1].strip()
    return ""


def _extract_two_char_hangul_nickname(raw_nick: str) -> str | None:
    cleaned = raw_nick.strip()
    if not cleaned:
        return None
    cleaned = re.sub(r"\([^)]*\)", " ", cleaned).strip()
    if is_valid_hangul_two_chars(cleaned):
        return cleaned
    for tok in re.split(r"[\s/,|]+", cleaned):
        tok_clean = re.sub(r"[^가-힣]", "", tok)
        if is_valid_hangul_two_chars(tok_clean):
            return tok_clean
    return None


def parse_step1_form(text: str) -> dict | None:
    raw_lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(raw_lines) < 3:
        return None

    content_lines = [
        l for l in raw_lines
        if l != "1)"
        and "입장 전 인증" not in l
        and "복붙 후 작성" not in l
    ]
    if len(content_lines) < 3:
        return None

    nick_line = next((l for l in content_lines if l.startswith("닉네임") or "2글자" in l), None)
    gender_line = next((l for l in content_lines if l.startswith("성별")), None)
    age_line = next((l for l in content_lines if l.startswith("나이") or l.startswith("년생")), None)
    tendency_line = next((l for l in content_lines if l.startswith("성향")), None)

    if nick_line and gender_line and age_line:
        nick_val = _extract_field_value(nick_line)
        gender_val = _extract_field_value(gender_line)
        age_val = _extract_field_value(age_line)
        tendency_val = _extract_field_value(tendency_line) if tendency_line else ""

        nickname = _extract_two_char_hangul_nickname(nick_val)
        gender = normalize_gender(gender_val)
        year2 = normalize_year2(age_val)
        tendency = normalize_tendency(tendency_val)

        if nickname and gender and year2:
            if not tendency:
                return {"error": "invalid_tendency"}
            return {
                "nickname": nickname,
                "gender": gender,
                "year2": year2,
                "tendency": tendency,
            }

    if 6 <= len(content_lines) <= 9:
        nickname = _extract_two_char_hangul_nickname(content_lines[0])
        gender = normalize_gender(content_lines[1])
        year2 = normalize_year2(content_lines[2])
        tendency = normalize_tendency(content_lines[5]) if len(content_lines) >= 6 else None
        if nickname and gender and year2:
            if not tendency:
                return {"error": "invalid_tendency"}
            return {
                "nickname": nickname,
                "gender": gender,
                "year2": year2,
                "tendency": tendency,
            }

    return None


def convert_m4a_to_wav_16k_mono(audio_bytes: bytes, tmpdir: str) -> str:
    in_path = os.path.join(tmpdir, "voice.m4a")
    wav_path = os.path.join(tmpdir, "voice.wav")

    with open(in_path, "wb") as f:
        f.write(audio_bytes)

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            in_path,
            "-af",
            "volume=2.5",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "wav",
            wav_path,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return wav_path


def transcribe_korean_speech(wav_path: str) -> str | None:
    recognizer = sr.Recognizer()
    with sr.AudioFile(wav_path) as source:
        audio_data = recognizer.record(source)
    try:
        return recognizer.recognize_google(audio_data, language="ko-KR")
    except sr.UnknownValueError:
        logger.warning("[STT] Google STT could not understand audio")
        return None
    except sr.RequestError as e:
        logger.warning("[STT] Google STT request failed: %s", e)
        return None
    except Exception as e:
        logger.warning("[STT] unexpected error: %s", e)
        return None


def verify_voice_greeting(transcript: str | None, profile: dict | None = None) -> bool:
    """
    음성 메시지 전사 결과에 '안녕' 포함 여부만 확인
    """
    if not transcript:
        return False
    compact = re.sub(r"\s+", "", transcript)
    return "안녕" in compact


def download_line_audio(message_id: str) -> bytes:
    with ApiClient(configuration) as api_client:
        blob_api = MessagingApiBlob(api_client)
        return blob_api.get_message_content(message_id)


def reply_messages(reply_token: str, texts: list[str]):
    messages = [TextMessage(text=t) for t in texts[:5]]
    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        line_bot_api.reply_message_with_http_info(
            ReplyMessageRequest(
                reply_token=reply_token,
                messages=messages,
            )
        )


def get_chat_id(event) -> str:
    source = getattr(event, "source", None)
    return (
        getattr(source, "group_id", None)
        or getattr(source, "room_id", None)
        or getattr(source, "user_id", None)
        or ""
    )


@app.route("/", methods=["GET"])
def health_check():
    return "Auth Bot is running.", 200


@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)

    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)

    return "OK"


@handler.add(MemberJoinedEvent)
def handle_member_joined(event):
    reply_messages(event.reply_token, [MSG_1])


@handler.add(MessageEvent, message=AudioMessageContent)
def handle_audio_message(event):
    user_id = getattr(event.source, "user_id", None)
    chat_id = get_chat_id(event)
    profile_key, profile = get_user_profile(user_id, chat_id=chat_id)

    try:
        audio_bytes = download_line_audio(event.message.id)
        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = convert_m4a_to_wav_16k_mono(audio_bytes, tmpdir)
            transcript = transcribe_korean_speech(wav_path)
    except Exception:
        logger.exception("[VOICE] audio processing error user_id=%s", user_id)
        reply_messages(event.reply_token, [MSG_VOICE_RETRY])
        return

    voice_ok = verify_voice_greeting(transcript, profile)

    logger.info(
        "[VOICE] user_id=%s voice_ok=%s transcript=%r profile=%s",
        user_id,
        voice_ok,
        transcript,
        profile,
    )

    if voice_ok:
        outputs = [MSG_3]
        if profile and profile.get("tendency") in TENDENCY_SYMBOL_MAP:
            outputs.append(
                build_nickname(
                    profile["nickname"],
                    profile["gender"],
                    profile["year2"],
                    profile["tendency"],
                )
            )
            clear_user_profile(profile_key)
        reply_messages(event.reply_token, outputs)
    else:
        reply_messages(event.reply_token, [MSG_VOICE_RETRY])


@handler.add(MessageEvent, message=TextMessageContent)
def handle_message(event):
    user_text = event.message.text.strip()
    user_id = getattr(event.source, "user_id", None)
    chat_id = get_chat_id(event)

    if user_text in MANUAL_REPLIES:
        outputs = [MANUAL_REPLIES[user_text]]
        if user_text == "3)":
            p_key, p = get_user_profile(user_id, chat_id=chat_id)
            if p and p.get("tendency") in TENDENCY_SYMBOL_MAP:
                outputs.append(
                    build_nickname(
                        p["nickname"],
                        p["gender"],
                        p["year2"],
                        p["tendency"],
                    )
                )
                clear_user_profile(p_key)
        reply_messages(event.reply_token, outputs)
        return

    parsed = parse_step1_form(user_text)
    if parsed:
        if parsed.get("error") == "invalid_tendency":
            reply_messages(event.reply_token, [MSG_TENDENCY_RETRY])
            return
        set_user_profile(user_id, chat_id, parsed)
        reply_messages(event.reply_token, [MSG_2])
        return

    parts = [p for p in re.split(r"[\s/]+", user_text) if p]
    if len(parts) == 4:
        nick, gender, raw_year, raw_tendency = parts
        tendency = normalize_tendency(raw_tendency)
        year2 = normalize_year2(raw_year)
        if is_valid_hangul_two_chars(nick) and gender in GENDER_EMOJI_MAP and year2 and tendency:
            reply_messages(event.reply_token, [build_nickname(nick, gender, year2, tendency)])


if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))
    app.run(host="0.0.0.0", port=port, debug=False)
