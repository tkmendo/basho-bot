"""抜書bot: Notionの投稿キューから1件選び、Xに投稿する。

投稿形式: 「本文 by 著者名 #PR Amazonリンク」
1件（日本語でおよそ140字）に収まらない引用は途中で切らず、リプライの連投で最後まで投稿する。
各投稿の末尾に (1/3) のような番号を付け、「by 著者名 #PR Amazonリンク」は最後の投稿にだけ付ける。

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
import re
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
P_AMAZON_LINK = "Amazonリンク"  # あれば ISBN より優先（コミックのまとめ買いページなど）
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


def set_post_url(page_id: str, post_url: str) -> None:
    body = {"properties": {P_POST_URL: {"url": post_url}}}
    http_json("PATCH", f"https://api.notion.com/v1/pages/{page_id}",
              notion_headers(), body)


# 連投の途中で止まったときは、ポストURLの末尾に進み具合を残す。
# 例: https://x.com/i/web/status/111#thread=1/3,last=111
# リンクとしては1件目の投稿が開く。最後まで投稿したら末尾を消す。
THREAD_MARK = "#thread="


def thread_progress_url(first_url: str, done: int, total: int, last_id: str) -> str:
    return f"{first_url}{THREAD_MARK}{done}/{total},last={last_id}"


def parse_thread_progress(url: str) -> tuple[str, int, int, str] | None:
    if THREAD_MARK not in url:
        return None
    first_url, mark = url.split(THREAD_MARK, 1)
    try:
        counts, last = mark.split(",last=")
        done, total = (int(n) for n in counts.split("/"))
    except ValueError:
        return None
    return first_url, done, total, last


def unfinished_thread() -> dict | None:
    # 投稿OKを外した行は、続きを投稿しない
    rows = notion_query({"and": [
        {"property": P_POST_URL, "url": {"contains": THREAD_MARK}},
        {"property": P_OK, "checkbox": {"equals": True}},
        {"property": P_AUTHOR, "rich_text": {"does_not_contain": UNSURE}},
    ]}, [{"property": P_POSTED_AT, "direction": "ascending"}])
    return rows[0] if rows else None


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


AMAZON_HOSTS = {"www.amazon.co.jp", "amazon.co.jp"}


def tagged_amazon_url(url: str) -> str | None:
    """投稿キューに入れた Amazon の URL を、余計な追跡用の文字を外してタグ付きにする。
    amazon.co.jp 以外の URL や読めない URL は None（使わない）。"""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.hostname not in AMAZON_HOSTS:
        return None
    tag = urllib.parse.quote(env("AMAZON_TAG"))
    m = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:[/?]|$)", parts.path)
    if m:  # 商品ページやまとめ買いページは /dp/ASIN だけに整える
        return f"https://www.amazon.co.jp/dp/{m.group(1)}?tag={tag}"
    path = parts.path.split("/ref=")[0] or "/"
    return f"https://www.amazon.co.jp{path}?tag={tag}"


def amazon_link(title: str, author: str, paper: bool = False, isbn: str = "",
                override: str = "") -> str:
    if override:
        url = tagged_amazon_url(override)
        if url:
            return url
        print(f"「{P_AMAZON_LINK}」が amazon.co.jp の URL ではないため使いません: {override}")
    asin = isbn10(isbn) if isbn else None
    if asin:  # 商品ページ。Xで書影入りのカードが表示される
        return f"https://www.amazon.co.jp/dp/{asin}?tag={urllib.parse.quote(env('AMAZON_TAG'))}"
    query = " ".join(s for s in (title, author) if s)
    category = "stripbooks" if paper else "digital-text"  # digital-text = Kindleストア
    params = urllib.parse.urlencode({"k": query, "i": category,
                                     "tag": env("AMAZON_TAG")})
    return f"https://www.amazon.co.jp/s?{params}"


SENTENCE_ENDS = "。．！？!?"
CLOSERS = "」』）)】〕》"
SOFT_BREAKS = "、，,；;：:"


def _break_kinds(text: str) -> dict[int, str]:
    """text[:i] で切ったときの切れ目の種類（sentence = 文の終わり、soft = 読点や空白）。"""
    kinds: dict[int, str] = {}
    i = 0
    while i < len(text):
        c = text[i]
        if c in SENTENCE_ENDS:
            j = i + 1
            while j < len(text) and (text[j] in CLOSERS or text[j] in SENTENCE_ENDS):
                j += 1
            kinds[j] = "sentence"
            i = j
            continue
        if c in SOFT_BREAKS or c.isspace():
            kinds[i + 1] = "soft"
        i += 1
    return kinds


def _split(quote: str, total: int, tail_w: int) -> list[str]:
    """引用を、番号の幅を total 件ぶんとして分ける。

    優先順位: 文字の途中で切らない > 投稿数を少なく > 読点より文の終わりで切る
    > 各投稿の長さをそろえる。最後の投稿には PR 情報の幅（tail_w）を空けておく。"""
    marker_w = weight(f"({total}/{total})")
    mid_budget = MAX_WEIGHT - marker_w
    last_budget = MAX_WEIGHT - marker_w - tail_w
    if last_budget <= 0:
        sys.exit("著者名が長すぎて、PR情報が1件の投稿に収まりません")
    n = len(quote)
    cum = [0]
    for c in quote:
        cum.append(cum[-1] + char_weight(c))
    kinds = _break_kinds(quote)
    # best[j] = quote[:j] を最後以外の投稿で分けたときの（費用, 直前の切れ目）
    best: list[tuple | None] = [None] * (n + 1)
    best[0] = ((0, 0, 0, 0), -1)
    for j in range(1, n):
        kind = kinds.get(j, "hard")
        add = (int(kind == "hard"), 1, int(kind == "soft"))
        for i in range(j - 1, -1, -1):
            w = cum[j] - cum[i]
            if w > mid_budget:
                break
            if best[i] is None:
                continue
            c = best[i][0]
            cost = (c[0] + add[0], c[1] + add[1], c[2] + add[2], c[3] + w * w)
            if best[j] is None or cost < best[j][0]:
                best[j] = (cost, i)
    final = None
    for i in range(1, n):
        w = cum[n] - cum[i]
        if w <= last_budget and best[i] is not None:
            c = best[i][0]
            cost = (c[0], c[1] + 1, c[2], c[3] + w * w)
            if final is None or cost < final[0]:
                final = (cost, i)
    if final is None:
        sys.exit("引用を連投に分けられませんでした")
    cuts = [n]
    k = final[1]
    while k > 0:
        cuts.append(k)
        k = best[k][1]
    cuts.append(0)
    cuts.reverse()
    return [quote[a:b].strip() for a, b in zip(cuts, cuts[1:])]


def build_posts(quote: str, author: str, link: str) -> list[str]:
    """投稿文のリストを返す。1件に収まらない引用は連投（スレッド）に分け、
    PR情報（by 著者 #PR リンク）は最後の投稿にだけ付ける。"""
    quote = unicodedata.normalize("NFC", quote).strip()
    suffix = f" by {author} #PR " if author else " #PR "
    tail_w = weight(suffix) + URL_WEIGHT
    if weight(quote) + tail_w <= MAX_WEIGHT:
        return [f"{quote}{suffix}{link}"]
    total = 2
    for _ in range(5):  # 件数の桁で番号の幅が変わるので、件数が決まるまで繰り返す
        parts = _split(quote, total, tail_w)
        if len(parts) == total:
            break
        total = len(parts)
    else:
        sys.exit("連投の分け方が決まりませんでした")
    posts = [f"{p}({i}/{total})" for i, p in enumerate(parts, 1)]
    posts[-1] = f"{posts[-1]}{suffix}{link}"
    return posts


def post_weight(text: str, link: str) -> int:
    if text.endswith(link):
        return weight(text[:-len(link)]) + URL_WEIGHT
    return weight(text)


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


def post_to_x(text: str, media_id: str | None = None, reply_to: str | None = None) -> str:
    headers = {"Authorization": oauth1_header("POST", X_POST_URL),
               "Content-Type": "application/json"}
    body: dict = {"text": text}
    if media_id:
        body["media"] = {"media_ids": [media_id]}
    if reply_to:  # 連投の2件目以降は、直前の投稿へのリプライにする
        body["reply"] = {"in_reply_to_tweet_id": reply_to}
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
                     "連投の1件目より前なら投稿キューは更新していないので、チャージ後の次の起動で同じ引用が投稿されます。\n"
                     "連投の途中なら、チャージ後の次の起動で続きから投稿します。\n"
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


THREAD_INTERVAL_SEC = 2  # 連投の間隔（秒）


def status_url(tweet_id: str) -> str:
    return f"https://x.com/i/web/status/{tweet_id}"


def show_posts(posts: list[str], link: str, start: int = 0) -> None:
    for i, text in enumerate(posts[start:], start + 1):
        head = f"{i}/{len(posts)}件目、" if len(posts) > 1 else ""
        print(f"--- 投稿文（{head}{post_weight(text, link)}/{MAX_WEIGHT}） ---")
        print(text)


def post_thread(page_id: str, posts: list[str], when: datetime, media_id: str | None = None,
                start: int = 0, reply_to: str | None = None, first_url: str = "") -> str:
    """posts[start:] を順に投稿し、1件ごとに投稿キューへ進み具合を書き戻す。

    1件目を投稿した時点で投稿日時とポストURLを書くので、途中で失敗しても
    同じ引用を頭から投稿し直すことはない。続きは次の起動で投稿する。"""
    total = len(posts)
    for i in range(start, total):
        if i > start:
            time.sleep(THREAD_INTERVAL_SEC)
        tweet_id = post_to_x(posts[i], media_id if i == 0 else None, reply_to)
        reply_to = tweet_id
        print(f"{i + 1}/{total}件目を投稿しました: {status_url(tweet_id)}")
        done = i + 1
        if i == 0:
            first_url = status_url(tweet_id)
            mark_posted(page_id, when, first_url if done == total
                        else thread_progress_url(first_url, done, total, tweet_id))
        elif done == total:
            set_post_url(page_id, first_url)
        else:
            set_post_url(page_id, thread_progress_url(first_url, done, total, tweet_id))
    return first_url


def row_parts(row: dict) -> tuple[list[str], str]:
    """投稿キューの行から投稿文のリストとリンクを作る。"""
    props = row["properties"]
    quote, title, author = plain(props[P_QUOTE]), plain(props[P_TITLE]), plain(props[P_AUTHOR])
    if UNSURE in author:
        sys.exit(f"著者が「{author}」のため投稿しません。投稿キューで著者を直してください。")
    title = title.replace(f"（{UNSURE}）", "").replace(UNSURE, "").strip()
    paper = props.get(P_PAPER, {}).get("checkbox", False)
    override_prop = props.get(P_AMAZON_LINK, {})
    override = override_prop.get("url") or plain(override_prop)
    link = amazon_link(title, author, paper, plain(props.get(P_ISBN, {})), override or "")
    return build_posts(quote, author, link), link


def resume_thread(row: dict, dry_run: bool) -> bool:
    """途中で止まった連投の続きを投稿する。続きを扱わなかったときは False を返す。"""
    url = row["properties"][P_POST_URL].get("url") or ""
    progress = parse_thread_progress(url)
    if progress is None:
        print(f"ポストURLの進み具合が読めないため、続きは投稿しません: {url}")
        if not dry_run:
            set_post_url(row["id"], url.split(THREAD_MARK, 1)[0])
        return False
    first_url, done, total, last_id = progress
    posts, link = row_parts(row)
    print(f"途中で止まった連投の続きがあります（{done}/{total}件まで投稿済み）: {first_url}")
    if len(posts) != total or not 0 < done < total:
        set_post_url(row["id"], first_url)
        sys.exit("投稿キューの引用か著者が変わったため、連投の分け方が前と合いません。"
                 "続きは投稿せず、ポストURLを1件目だけに戻しました。")
    show_posts(posts, link, done)
    if dry_run:
        print("DRY_RUN のため投稿しません。")
        return True
    post_thread(row["id"], posts, datetime.now(timezone.utc), start=done,
                reply_to=last_id, first_url=first_url)
    print(f"連投を最後まで投稿しました: {first_url}")
    return True


# ---------------- main ----------------

def main() -> None:
    dry_run = os.environ.get("DRY_RUN") == "1"
    force = os.environ.get("FORCE") == "1"
    now = datetime.now(timezone.utc)
    target = os.environ.get("TARGET_PAGE", "").strip()

    # 連投の途中で止まったものがあれば、投稿枠に関係なく先に続きを投稿する
    if not target:
        pending = unfinished_thread()
        if pending and resume_thread(pending, dry_run):
            return

    if not force:
        start = current_slot_start(now, os.environ.get("SLOTS_JST", DEFAULT_SLOTS))
        last = last_posted_at()
        if last and last >= start:
            print(f"{start.astimezone(JST):%m/%d %H:%M}（日本時間）の枠はもう投稿済みです。")
            return

    row = get_page(target) if target else pick_next()
    if row is None:
        print("投稿OKの引用がありません。")
        return

    posts, link = row_parts(row)
    show_posts(posts, link)
    props = row["properties"]
    photo = photo_url(props)
    if photo:
        data, ctype = download(photo[0])
        print(f"写真: {photo[1]}（{ctype}, {len(data) // 1024}KB、1件目に付けます）")

    if dry_run:
        print("DRY_RUN のため投稿しません。")
        return

    media_id = upload_media(data, ctype, photo[1]) if photo else None
    url = post_thread(row["id"], posts, now, media_id)
    print(f"投稿しました: {url}")


if __name__ == "__main__":
    main()
