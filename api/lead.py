#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
/api/lead  상담신청 접수 (Vercel Python 서버리스 함수)

브라우저 -> /api/lead -> ① 구글 앱스 스크립트(시트 저장) ② 텔레그램 알림.
프론트가 앱스 스크립트에 직접 no-cors 로 쏘던 걸 서버로 옮겨 응답을 읽을 수 있게 했다.
환경변수: TG_TOKEN(필수), TG_CHAT_ID(없으면 봇의 최근 대화에서 자동 조회)
"""

import json
import os
import re
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

SCRIPT_URL = "https://script.google.com/macros/s/AKfycbx5nP_Q7hM6oWC8KEw6NWQ4Yao4uTdFIDNMjcXRZPuV0dc_r7FRvKdlTSEE4CVdXXHl/exec"
TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")

FIELDS = [("name", "이름"), ("phone", "연락처"), ("gender", "성별"), ("age", "나이"), ("prevStudy", "학습경험"),
          ("level", "레벨"), ("reason", "목적"), ("source", "유입경로"),
          ("contactMethod", "연락방법"), ("testDate", "희망 테스트 날짜"), ("testTime", "희망 테스트 시간"),
          ("request", "요청사항"), ("sourcePage", "유입 페이지")]


KST = timezone(timedelta(hours=9))


def _minor(data):
    age = str(data.get("age", "")).strip()
    if age == "14세 미만":  # /start 폼은 나이대 선택형
        return True
    try:
        return int(age) < 14
    except ValueError:
        return False


def fmt_phone(v):
    """01012345678 → 010-1234-5678. 하이픈 없는 숫자는 시트가 숫자로 읽어 맨 앞 0을 뗀다."""
    d = re.sub(r"\D", "", v)
    if not (d.startswith("0") and 9 <= len(d) <= 11):
        return v  # 국내 번호 꼴이 아니면 받은 그대로 둔다
    head = 2 if d.startswith("02") else 3
    return "%s-%s-%s" % (d[:head], d[head:-4], d[-4:])


def validate(data):
    """개인정보 동의 확인. 문제가 있으면 오류 문자열, 없으면 None."""
    if data.get("privacyConsent") is not True:
        return "consent required"
    if _minor(data) and data.get("guardianConsent") is not True:
        return "consent required"
    return None


def _post(url, payload, timeout=10):
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def _chat_id():
    global TG_CHAT_ID
    if TG_CHAT_ID:
        return TG_CHAT_ID
    # ponytail: 환경변수 없으면 봇에게 마지막으로 말 건 사람의 chat_id 사용
    with urllib.request.urlopen("https://api.telegram.org/bot%s/getUpdates" % TG_TOKEN, timeout=10) as r:
        for u in reversed(json.load(r).get("result", [])):
            chat = (u.get("message") or u.get("my_chat_member") or {}).get("chat", {})
            if chat.get("id"):
                TG_CHAT_ID = str(chat["id"])
                return TG_CHAT_ID
    return ""


def notify_telegram(data):
    if not TG_TOKEN:
        return "no-token"
    chat_id = _chat_id()
    if not chat_id:
        return "no-chat"
    lines = ["📩 이지스피크 상담신청"] + ["%s: %s" % (label, data.get(k) or "-") for k, label in FIELDS]
    lines.append("개인정보 동의: 동의 (%s KST)" % datetime.now(KST).strftime("%Y-%m-%d %H:%M"))
    if _minor(data):
        lines.append("보호자 동의: 동의")
    return send_telegram(chat_id, "\n".join(lines))


def send_telegram(chat_id, text, attempts=2):
    # 알림이 조용히 사라지지 않도록 1회 재시도 (urlopen 은 4xx/5xx 에서 예외를 던진다)
    last = ""
    for _ in range(attempts):
        try:
            status, body = _post("https://api.telegram.org/bot%s/sendMessage" % TG_TOKEN,
                                 {"chat_id": chat_id, "text": text}, timeout=8)
            if status == 200:
                return "ok"
            last = body[:200]
        except Exception as e:
            last = "error: %s" % e
    return last


class handler(BaseHTTPRequestHandler):

    def _json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return self._json(400, {"ok": False, "error": "bad json"})
        if not isinstance(data, dict) or not data.get("name") or not data.get("phone"):
            return self._json(400, {"ok": False, "error": "name/phone required"})
        if validate(data):
            return self._json(400, {"ok": False, "error": "consent required"})
        data = {k: str(data.get(k, ""))[:200 if k == "sourcePage" else 500] for k, _ in FIELDS}
        data["phone"] = fmt_phone(data["phone"])

        # 텔레그램을 먼저 보낸다: 느린 앱스 스크립트 때문에 함수가 끊겨도 알림(=신청 기록 백업)은 남는다
        try:
            tg = notify_telegram(data)
        except Exception as e:
            tg = "error: %s" % e

        try:
            sheet_status, _ = _post(SCRIPT_URL, data, timeout=20)
            if sheet_status >= 400:
                raise RuntimeError("http %s" % sheet_status)
        except Exception as e:  # 시트 실패는 접수 실패 — 알림으로 수동 기록을 요청한다
            if tg == "ok":
                send_telegram(_chat_id(), "⚠ 위 신청(%s) 구글시트 저장 실패 — 수동 기록 필요\n%s"
                              % (data.get("name"), str(e)[:150]))
            return self._json(502, {"ok": False, "error": "sheet: %s" % e, "telegram": tg})

        self._json(200, {"ok": True, "sheet": "ok", "telegram": tg})

    def do_GET(self):
        self._json(405, {"ok": False, "error": "POST only"})

    def log_message(self, *a):
        pass


if __name__ == "__main__":  # 자체 점검: python3 api/lead.py (네트워크 호출 없음)
    assert validate({"age": "30"}) == "consent required"
    assert validate({"age": "10", "privacyConsent": True}) == "consent required"
    assert validate({"age": "10", "privacyConsent": True, "guardianConsent": True}) is None
    assert validate({"age": "30", "privacyConsent": True}) is None
    assert fmt_phone("01012345678") == "010-1234-5678"
    assert fmt_phone("010 1234 5678") == "010-1234-5678"
    assert fmt_phone("010-1234-5678") == "010-1234-5678"
    assert fmt_phone("0111234567") == "011-123-4567"
    assert fmt_phone("0212345678") == "02-1234-5678"
    assert fmt_phone("021234567") == "02-123-4567"
    assert fmt_phone("+82 10 1234 5678") == "+82 10 1234 5678"
    assert validate({"age": "14세 미만", "privacyConsent": True}) == "consent required"
    assert validate({"age": "20대", "privacyConsent": True}) is None
    print("lead self-check OK")
