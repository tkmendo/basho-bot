# basho-bot

Notionの抜書から選んだ引用を、37分ごとにXへ投稿するボットです。

投稿形式: `本文 by 著者名 #PR Amazonリンク`

## 仕組み
- GitHub Actions が10分ごとに `bot.py` を起動します。
- Notionの投稿キューで、前回の投稿から37分以上たっていれば、「投稿OK」で未投稿の引用を1件投稿します。
- 全部投稿し終わったら、いちばん前に投稿したものから順に再投稿します。

## 必要な Secrets（Settings → Secrets and variables → Actions）
| 名前 | 中身 |
|---|---|
| NOTION_TOKEN | Notionインテグレーション「抜書bot」のトークン |
| NOTION_QUEUE_DB_ID | 投稿キューのデータベースID |
| X_API_KEY / X_API_SECRET | Xのコンシューマーキー / シークレット |
| X_ACCESS_TOKEN / X_ACCESS_TOKEN_SECRET | Xのアクセストークン / シークレット |
| AMAZON_TAG | AmazonアソシエイトのトラッキングID（〜-22） |

## オン・オフ
Settings → Secrets and variables → Actions → Variables タブで、`BOT_ENABLED` を `true` にすると定期投稿が始まります。`false` にするか削除すると止まります。

## 投稿間隔
Variables タブで `INTERVAL_MINUTES`（分）を設定すると変えられます。未設定なら37分です。起動は10分ごとなので、実際の間隔は設定値〜設定値＋10分になります。

## リンク先
「ISBN」列が入っていれば、Amazonの商品ページにリンクします（Xで書影入りのカードが出ます）。ISBNは Actions → fill-isbn を実行すると国立国会図書館サーチから自動で埋まります。

ISBNが空なら、Kindleストアの検索結果です。Kindle版がない本は、投稿キューの「紙の本」にチェックを入れると紙の本の検索になります。

## 写真
投稿キューの「写真」列に画像（JPEG/PNG、5MB以下）を添付すると、1枚目を投稿に付けます。自分が権利を持つ写真だけを使ってください。

## 手動実行
Actions → post → Run workflow。`dry_run` にチェックすると、投稿せずに投稿文だけを確認できます。

## 著者が「要確認」の行
著者に「要確認」を含む行は投稿しません（再投稿の対象にもなりません）。著者を直すと投稿の対象に戻ります。書名に付いた「（要確認）」は、Amazon検索のリンクを作るときだけ取り除きます。

## 投稿が失敗するとき
Actions のログに `402 Payment Required`（credits depleted）と出ていたら、X APIのクレジットが尽きています。コードの問題ではありません。https://console.x.com でクレジットを追加するか、自動チャージを設定してください。投稿キューは更新されないので、チャージ後の次の起動で同じ引用から投稿が再開します。
