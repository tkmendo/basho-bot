# basho-bot

Notionの抜書から選んだ引用を、1日6回（日本時間 7、10、13、16、19、22時）Xへ投稿するボットです。

投稿形式: `本文 by 著者名 #PR Amazonリンク`

## 仕組み
- 投稿枠は日本時間の 7、10、13、16、19、22時です。各枠のあと最初の起動で、「投稿OK」で未投稿の引用を1件投稿します。同じ枠では2回投稿しません。
- 起動のきっかけは2つあります。GitHub Actions の定期実行（各枠の5分、25分、45分）と、外部スケジューラ（cron-job.org など）からの手動実行（workflow_dispatch）です。GitHub の定期実行は混雑時に間引かれるため、外部スケジューラを主にします。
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

## 投稿枠
Variables タブで `SLOTS_JST`（日本時間の時、カンマ区切り。例 `0,2,4,6,8,10,12,14,16,18,20,22`）を設定すると変えられます。変えたときは post.yml の cron と外部スケジューラの時刻も合わせてください。

## 外部スケジューラの設定（cron-job.org の例）
1. GitHub で fine-grained personal access token を作る。対象リポジトリは basho-bot だけ、権限は Actions の Read and write だけ。
2. cron-job.org でジョブを作る。
   - URL: `https://api.github.com/repos/tkmendo/basho-bot/actions/workflows/post.yml/dispatches`
   - メソッド: POST
   - ヘッダー: `Authorization: Bearer <トークン>`、`Accept: application/vnd.github+json`
   - 本文: `{"ref":"main","inputs":{"dry_run":"false"}}`
   - 時刻: 日本時間 7、10、13、16、19、22時の 2分（タイムゾーンを Asia/Tokyo にする）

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
