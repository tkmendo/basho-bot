"""抜書bot: Notionの投稿キューから1件選び、Xに投稿する。

投稿形式: 「本文 by 著者名 #PR Amazonリンク」

必要な環境変数:
  NOTION_TOKEN, NOTION_QUEUE_DB_ID,
  X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN, X_ACCESS_TOKEN_SECRET,
  AMAZON_TAG
任意:
  DRY_RUN=1          投稿せずに投稿文を表示するだけ
  FORCE=1            間隔チェックを無視して投稿する
  SLOTS_JST          投稿する時刻（日本時間の時、カンマ区切り、既定 0,2,4,6,8,10,12,14,16,18,20,22）。
                     各時刻のあと最初の起動で1件だけ投稿し、同じ枠ではもう投稿しない。
  TARGET_PAGE        投稿キューの特定の行（URLかID）を投稿する
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

NOTION_VERSION = "2022-06-28"
X_POST_URL = "https://api.x.com/2/tweets"
X_MEDIA_URL = "https://api.x.com/2/media/upload"
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_WEIGHT = 280  # X の上限（日本語1文字=2、URL=23）
URL_WEIGHT = 23

# Notion 投稿キューのプロパティ名
P_QUOTE = "引用"
P_TITLE = "書名"
P_AUTHOR = "著者"
P_OK = "投稿OK"
P_POSTED_AT = "投稿日時"
P_POST_URL = "ポストURL"
P_PHOTO = "写真"  # 1枚目の画像を投稿に添付
P_ISBN = "ISBN"  # あれば商品ページ（書影カード）にリンク
P_PAPER = "紙の本"  # チェックありなら紙の本、なしならKindleストアで検索


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None or value == "":
        sys.exit(f"環境変数 {name} が設定されていません")
    return value


def http_json(method: str, url: str, headers: dict, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        sys.exit(f"{method} {url} が失敗しました: {e.code} {detail}")


# ---------------- Notion ----------------

def notion_headers() -> dict:
    return {
        "Authorization": f"Bearer {env('NOTION_TOKEN')}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


def notion_query(filter_: dict, sorts: list, page_size: int = 1) -> list:
    db = env("NOTION_QUEUE_DB_ID")
    body = {"filter": filter_, "sorts": sorts, "page_size": page_size}
    res = http_json("POST", f"https://api.notion.com/v1/databases/{db}/query",
                    notion_headers(), body)
    return res.get("results", [])


def plain(prop: dict) -> str:
    items = prop.get("title") or prop.get("rich_text") or []
    return "".join(i.get("plain_text", "") for i in items).strip()


def last_posted_at() -> datetime | None:
    rows = notion_query({"property": P_POSTED_AT, "date": {"is_not_empty": True}},
                        [{"property": P_POSTED_AT, "direction": "descending"}])
    if not rows:
        return None
    start = rows[0]["properties"][P_POSTED_AT]["date"]["start"]
    return datetime.fromisoformat(start.replace("Z", "+00:00"))


UNSURE = "要確認"  # 著者がこの語を含む行は、確認が済むまで投稿しない


def pick_next() -> dict | None:
    ok = {"and": [
        {"property": P_OK, "checkbox": {"equals": True}},
        {"property": P_AUTHOR, "rich_text": {"does_not_contain": UNSURE}},
    ]}
    # 1) 未投稿のものを古い順に
    rows = notion_query(
        {"and": ok["and"] + [{"property": P_POSTED_AT, "date": {"is_empty": True}}]},
        [{"timestamp": "created_time", "direction": "ascending"}])
    if rows:
        return rows[0]
    # 2) 全部投稿済みなら、いちばん前に投稿したものを再投稿
    rows = notion_query(ok, [{"property": P_POSTED_AT, "direction": "ascending"}])
    return rows[0] if rows else None


def get_page(ref: str) -> dict:
    page_id = ref.rstrip("/").split("/")[-1].split("?")[0].split("-")[-1]
    return http_json("GET", f"https://api.notion.com/v1/pages/{page_id}", notion_headers())


def mark_posted(page_id: str, when: datetime, post_url: str) -> None:
    body = {"properties": {
        P_POSTED_AT: {"date": {"start": when.isoformat()}},
        P_POST_URL: {"url": post_url},
    }}
    http_json("PATCH", f"https://api.notion.com/v1/pages/{page_id}",
              notion_headers(), body)


# ---------------- 投稿文 ----------------

def char_weight(ch: str) -> int:
    # X の twitter-text 準拠の近似: Latin 系の範囲は 1、それ以外は 2
    cp = ord(ch)
    if (0 <= cp <= 4351 or 8192 <= cp <= 8205 or 8208 <= cp <= 8223
            or 8242 <= cp <= 8247):
        return 1
    return 2


def weight(text: str) -> int:
    return sum(char_weight(c) for c in unicodedata.normalize("NFC", text))


def isbn10(isbn: str) -> str | None:
    """ISBN-13(978)/ISBN-10 を Amazon の ASIN（=ISBN-10）にする。"""
    digits = "".join(c for c in isbn.upper() if c.isdigit() or c == "X")
    if len(digits) == 10:
        return digits
    if len(digits) == 13 and digits.startswith("978"):
        core = digits[3:12]
        total = sum((10 - i) * int(d) for i, d in enumerate(core))
        check = (11 - total % 11) % 11
        return core + ("X" if check == 10 else str(check))
    return None


def amazon_link(title: str, author: str, paper: bool = False, isbn: str = "") -> str:
    asin = isbn10(isbn) if isbn else None
    if asin:  # 商品ページ。Xで書影入りのカードが表示される
        return f"https://www.amazon.co.jp/dp/{asin}?tag={urllib.parse.quote(env('AMAZON_TAG'))}"
    query = " ".join(s for s in (title, author) if s)
    category = "stripbooks" if paper else "digital-text"  # digital-text = Kindleストア
    params = urllib.parse.urlencode({"k": query, "i": category,
                                     "tag": env("AMAZON_TAG")})
    return f"https://www.amazon.co.jp/s?{params}"


def build_text(quote: str, author: str, link: str) -> str:
    suffix = f" by {author} #PR " if author else " #PR "
    budget = MAX_WEIGHT - weight(suffix) - URL_WEIGHT
    if weight(quote) > budget:
        out, used = "", weight("…")
        for c in quote:
            if used + char_weight(c) > budget:
                break
            out += c
            used += char_weight(c)
        quote = out.rstrip() + "…"
    return f"{quote}{suffix}{link}"


# ---------------- X (OAuth 1.0a) ----------------

def _pct(s: str) -> str:
    return urllib.parse.quote(s, safe="~")


def oauth1_header(method: str, url: str) -> str:
    oauth = {
        "oauth_consumer_key": env("X_API_KEY"),
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_token": env("X_ACCESS_TOKEN"),
        "oauth_version": "1.0",
    }
    # JSON ボディは署名に含めない
    param_str = "&".join(f"{_pct(k)}={_pct(v)}" for k, v in sorted(oauth.items()))
    base = "&".join([method.upper(), _pct(url), _pct(param_str)])
    key = f"{_pct(env('X_API_SECRET'))}&{_pct(env('X_ACCESS_TOKEN_SECRET'))}"
    sig = base64.b64encode(hmac.new(key.encode(), base.encode(), hashlib.sha1).digest())
    oauth["oauth_signature"] = sig.decode()
    return "OAuth " + ", ".join(f'{_pct(k)}="{_pct(v)}"' for k, v in sorted(oauth.items()))


def photo_url(props: dict) -> tuple[str, str] | None:
    files = props.get(P_PHOTO, {}).get("files", [])
    if not files:
        return None
    f = files[0]
    url = (f.get("file") or f.get("external") or {}).get("url")
    return (url, f.get("name", "photo.jpg")) if url else None


def download(url: str) -> tuple[bytes, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "basho-bot"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = resp.read(MAX_IMAGE_BYTES + 1)
        ctype = resp.headers.get_content_type()
    if len(data) > MAX_IMAGE_BYTES:
        sys.exit("写真が5MBを超えています")
    if not ctype.startswith("image/"):
        sys.exit(f"写真が画像ではありません（{ctype}）")
    return data, ctype


def upload_media(data: bytes, ctype: str, filename: str) -> str:
    boundary = "----basho" + secrets.token_hex(12)
    parts = []
    for name, value in (("media_category", "tweet_image"),):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="media"; filename="{filename}"\r\n'
                 f"Content-Type: {ctype}\r\n\r\n".encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    req = urllib.request.Request(X_MEDIA_URL, data=body, method="POST", headers={
        "Authorization": oauth1_header("POST", X_MEDIA_URL),  # multipart は署名に含めない
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            res = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        sys.exit(f"写真のアップロードに失敗しました: {e.code} {e.read().decode(errors='replace')}")
    return res["data"]["id"]


def post_to_x(text: str, media_id: str | None = None) -> str:
    headers = {"Authorization": oauth1_header("POST", X_POST_URL),
               "Content-Type": "application/json"}
    body: dict = {"text": text}
    if media_id:
        body["media"] = {"media_ids": [media_id]}
    data = json.dumps(body).encode()
    req = urllib.request.Request(X_POST_URL, data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            res = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        if e.code == 402:
            # X API は従量課金。クレジットが尽きると 402 credits-depleted が返る
            sys.exit("Xへの投稿に失敗しました: X APIのクレジットが尽きています（402 Payment Required）。\n"
                     "https://console.x.com でクレジットを追加するか、自動チャージを設定してください。\n"
                     "Notionの投稿キューは更新していないので、チャージ後の次の起動で同じ引用が投稿されます。\n"
                     f"X の応答: {detail}")
        sys.exit(f"POST {X_POST_URL} が失敗しました: {e.code} {detail}")
    return res["data"]["id"]


# ---------------- 投稿枠 ----------------

JST = timezone(timedelta(hours=9))
DEFAULT_SLOTS = "0,2,4,6,8,10,12,14,16,18,20,22"


def current_slot_start(now: datetime, slots: str) -> datetime:
    """now の直前の投稿枠（日本時間の時刻）の開始時刻を返す。"""
    hours = sorted({int(h) for h in slots.split(",") if h.strip()})
    if not hours or any(not 0 <= h <= 23 for h in hours):
        sys.exit(f"SLOTS_JST が正しくありません: {slots}")
    local = now.astimezone(JST)
    today = local.replace(minute=0, second=0, microsecond=0)
    past = [today.replace(hour=h) for h in hours if h <= local.hour]
    if past:
        return past[-1]
    return (today - timedelta(days=1)).replace(hour=hours[-1])


# ---------------- main ----------------

def main() -> None:
    dry_run = os.environ.get("DRY_RUN") == "1"
    force = os.environ.get("FORCE") == "1"
    now = datetime.now(timezone.utc)

    if not force:
        start = current_slot_start(now, os.environ.get("SLOTS_JST", DEFAULT_SLOTS))
        last = last_posted_at()
        if last and last >= start:
            print(f"{start.astimezone(JST):%m/%d %H:%M}（日本時間）の枠はもう投稿済みです。")
            return

    target = os.environ.get("TARGET_PAGE", "").strip()
    row = get_page(target) if target else pick_next()
    if row is None:
        print("投稿OKの引用がありません。")
        return

    props = row["properties"]
    quote, title, author = plain(props[P_QUOTE]), plain(props[P_TITLE]), plain(props[P_AUTHOR])
    if UNSURE in author:
        sys.exit(f"著者が「{author}」のため投稿しません。投稿キューで著者を直してください。")
    title = title.replace(f"（{UNSURE}）", "").replace(UNSURE, "").strip()
    paper = props.get(P_PAPER, {}).get("checkbox", False)
    link = amazon_link(title, author, paper, plain(props.get(P_ISBN, {})))
    text = build_text(quote, author, link)
    print(f"--- 投稿文（{weight(text[:-len(link)]) + URL_WEIGHT}/{MAX_WEIGHT}） ---")
    print(text)
    photo = photo_url(props)
    if photo:
        data, ctype = download(photo[0])
        print(f"写真: {photo[1]}（{ctype}, {len(data) // 1024}KB）")

    if dry_run:
        print("DRY_RUN のため投稿しません。")
        return

    media_id = upload_media(data, ctype, photo[1]) if photo else None
    tweet_id = post_to_x(text, media_id)
    url = f"https://x.com/i/web/status/{tweet_id}"
    mark_posted(row["id"], now, url)
    print(f"投稿しました: {url}")


if __name__ == "__main__":
    main()
