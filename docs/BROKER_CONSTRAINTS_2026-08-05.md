# ブローカー実装制約（2026-08-05確認）

確認日：2026-08-05  
対象：OANDA証券株式会社、楽天証券株式会社  
情報源：各社の公式サイト・公式ヘルプ・公式開発者資料

この文書は、Phase 4以降のデータ取得、EA、リスク制御に使う時点情報である。取引条件は変更され得るため、デモ開始前と本番昇格前に同じ項目を再確認する。

## 結論

- 主系はOANDA東京サーバーのMT5スタンダードプランとする。
- OANDA MT4は新規実装対象にしない。新規申込は2026-03-27に終了し、本番・デモとも2026-11-27に終了予定である（[OANDA公式FAQ](https://help.oanda.jp/oanda/faq/show/222?site_domain=default)）。
- 楽天MT4は第二ブローカーでの再現性確認に使う。週次の手動再ログインが必要なため、完全無人の主系とはしない（[楽天証券のお知らせ](https://www.rakuten-sec.co.jp/smartphone/info/info20260508-01.html)）。
- OANDA REST APIは当面の主経路にしない。利用資格と口座条件があり、価格streamも全ティックではない（[OANDA API](https://www.oanda.jp/platform/api)、[Pricing API](https://developer.oanda.com/rest-live-v20/pricing-ep/)）。

## OANDA東京MT5

### 口座・EA

- MT5スタンダードプランはEAを利用できる。裁量プランはEA不可である（[口座種類](https://www.oanda.jp/account_type)）。
- MT5デモでもEAを利用できるが、デモのレート、spread、swapは本番と異なる。本番コスト推定へそのまま流用しない（[デモEA](https://help.oanda.jp/oanda/faq/show/225?site_domain=default)、[本番との差](https://help.oanda.jp/oanda/faq/show/211?site_domain=default)）。
- デモ期限は原則30日であり、継続条件は会員ステータスに依存する（[デモ期限](https://help.oanda.jp/oanda/faq/show/213?site_domain=default)）。

### 注文・証拠金

- 原則の最小取引量は1,000通貨。MXNJPYとCNHJPYは10,000通貨で、MT5の1回最大注文は1,000,000通貨である。
- 個人口座の必要証拠金は4%以上、最大レバレッジは25倍である。
- 証拠金維持率100%以下でロスカットが発動し、損失の大きい建玉から決済される。ゼロカットではなく、預託額を超えた損失の負担が残り得る。
- 同一口座・同一銘柄の成行、指値、逆指値は1秒5件までで、超過注文は約定しない。
- 毎週火曜から金曜のNYクローズ前後6分間は、注文約定とレート更新が停止する。

上記の取引条件はOANDAの[東京サーバーMT5取引概要](https://www.oanda.jp/fx/ty3/about)と[ゼロカットFAQ](https://help.oanda.jp/oanda/faq/show/973?site_domain=default)による。

実装では5件/秒より十分低い内部発注上限、メンテナンスblackout、再接続後の建玉・注文照合完了まで新規停止を必須とする。数秒間隔のscalpingは一律禁止ではないが、システムやcover取引へ影響する挙動は制限され得るため、高頻度戦略を前提にしない（[scalping FAQ](https://help.oanda.jp/oanda/faq/show/231?site_domain=default)）。

### 市場データ

- OANDAは口座保有者向けに、実配信したMT5用tick dataを無料提供している。確認できる対象はUSDJPY、EURJPY、EURUSD、GBPJPYの4銘柄で、2016-09以降である（[historical data FAQ](https://help.oanda.jp/oanda/faq/show/965?site_domain=default)）。
- 公式のMT5 Python例でも`copy_ticks_range`によるBid/Ask取得が示されている（[MT5 Python取得例](https://www.oanda.jp/lab-education/ea_trading/beginner/mt5api_python_get_data/)）。
- それ以外の銘柄は、terminal接続後に履歴深度、欠損、同時Bid/Askを実測するまで利用可と判定しない。
- REST historical APIはBid/Ask candleを取得できるが最小5秒足であり、完全な過去tickの代替にしない（[instrument candle定義](https://developer.oanda.com/rest-live-v20/instrument-df/)）。

Phase 2の最初の実データは、公式tick提供対象4銘柄を優先する。server、symbol、取得経路ごとに別datasetとして保存し、デモ提示値、本番tick、REST candleを混同しない。

## 楽天MT4

### 口座・EA・運用継続性

- 楽天MT4ではEAを本番・デモで使用できるが、EA自体はサポート対象外である（[楽天MT4](https://www.rakuten-sec.co.jp/web/fx/mt4/)）。
- MT5またはFX向け公開REST/FIX APIは、確認した公式資料では確認できない。このプロジェクトではMT4のみを実装対象とする。
- 2026-05-25以降、login password発行後2分以内のloginが必要である。自動loginは週内だけで、毎週土曜15～20時頃の強制logout後は、人がpasswordを再発行してloginする（[公式変更案内](https://www.rakuten-sec.co.jp/smartphone/info/info20260508-01.html)）。

したがって楽天MT4では、logout検知時に新規注文を禁止し、人による再login後も建玉・注文・残高の照合が完了するまで停止する。週越しの完全無人運用を完成条件にしない。

### 注文・証拠金

- 最小1,000通貨、1回最大2,000,000通貨である。
- 個人口座の必要証拠金は想定元本の4%、最大レバレッジは25倍である。
- 証拠金維持率100%以下で、損失の大きい建玉から100%超へ戻るまでロスカットされる。
- 口座残高を超える損失には弁済義務がある。
- 毎営業日6:55～7:10は取引不可で、米国夏時間は1時間前倒しとなる。
- terminal側trailing stopはterminal稼働中だけ更新される。server側の固定stopを必須とする。

詳細は[楽天MT4取引ルール](https://www.rakuten-sec.co.jp/web/fx/mt4/rule.html)による。集中時の成行・streaming注文失効と、過度な短時間売買・自動売買・価格取得への制限可能性を考慮し、発注頻度を保守的に制限する（[不適切取引に関する案内](https://www.rakuten-sec.co.jp/web/info/info20101202-01.html)）。

### 市場データ

楽天MT4のhistory centerからCSV出力できるデータは、公式guide上MetaQuotes提供とされる（[楽天MT4 guide PDF](https://www.rakuten-sec.co.jp/web/fx/pdf/mt4_guide.pdf)）。楽天実配信の過去Bid/Ask tick downloadは確認できないため、過去検証の一次データとして扱わない。実配信Bid/Askは、実装済みcollectorで今後をforward収集し、欠損と再login区間を明示する。

## リスク設計への強制反映

両社とも預託額を超える損失があり得るため、「100万円までの損失」をbrokerのロスカットだけでは保証できない。以下をEA実装前の固定要件とする。

- broker上限より低い内部レバレッジ・必要証拠金使用率上限
- server-side stopとgap損失buffer
- 日次、週次、累積drawdown停止
- 古い価格、maintenance、logout、回線断、照合不一致時の新規停止
- 1銘柄あたりの内部発注rate limit
- broker条件変更を検知する定期snapshotと、本番昇格前の再確認

## 次の外部クリティカルパス

人の操作が必要なのは次の4点である。

1. OANDA東京MT5スタンダードの本番またはデモsub-accountであることを確認する。
2. 公式MT5／MetaEditor 5を導入する。
3. 認証情報をrepositoryへ保存せず、人がterminalへloginする。
4. 公式tick dataをdownloadする、または短期範囲をterminalからexportする。

それまでは、ローカルの統計検証、戦略実装、合成データテスト、EAの発注禁止状態機械まで自動で進められる。
