# LocalBrain v4 の PC70 サーバー構成

この文書は R518 で確認したサーバー構成の参照です。リポジトリではサーバーの実装と設定例を管理します。動作中の配備を再現するには、管理者が照合したローカル資産と運用構成を用意してください。

## 推論と連携

| 項目 | PC70の採用値 |
| --- | --- |
| Strata | App 0.2.32、Control 0.1.82、Engine 0.1.81 CUDA 12.9 |
| Engine | メインの strata.exe |
| モデル | Qwen4-35B-A3B GSQ-RCO IQ3_XXS |
| 推論 | 同時1、Context 131,072、KV INT8、prefill 512 |
| 資産 | NVMe上のBF16 PLE direct、Expertはメモリマップ |
| MTP | 通常推論で有効、ドラフト3トークン |
| 資源 | 参考機のRAM 32 GiB、専用VRAM 12 GiB。開始時空きRAM 18.5 GiB、空きVRAM 9 GiB、運転中RAM床5 GiB |

[構成とモデル資産の参照目録](../config/qwen4-pc70.example.json) は運転実績の記録です。設定値はハードウェアとレビュー済みの実行プロファイルに依存します。新しい環境の承認や資源の自動測定に使うファイルではありません。

- ブラウザ Chat は既存の共有履歴とOCRを使えます。旧Slack承認リンクは廃止済みです。
- Slack ではPC70が画像の受信、OCR、Qwen4補正、元スレッドへの返却を担当します。OCR専用運用の権限と宛先はローカルで管理します。 LocalLLM_Client由来の受信部の整合とビルドは [PC70 Slack OCR受信ホスト](../integrations/pc70-slack-ocr/README.md) を参照してください。
- PC70のContinueはループバックの /local-editor/v1/ を使用します。既存の config/private-site.json に qwen4_local_editor_token_sha256 を設定した場合だけ接続できます。値は手元の高エントロピーBearerのSHA-256です。平文BearerはContinueの本人用設定に保存します。
- PC73のContinueは既存のBridgeと相互TLSでFrontへ接続します。実機切替にはPC73側のQwen4対応Bridgeが必要です。

## ローカルで用意する実行資産

1. 採用版の正規配布物、モデル、トークナイザー、変換物をローカルに配置し、サイズとSHA-256を照合します。config/private-site.json の qwen4_model_root に採用モデル一式の絶対パスを設定します。リポジトリの例には実パスや秘密値を入れません。
2. 既存のレビュー済み配備の署名、sizing、実行主体、TLSと認証の設定、公開鍵と秘密鍵を管理用のローカル領域に保全します。現行の deploy manifest はローカルの構成プロファイル、配布物、所有者とデバイスの照合証跡、固定の補助モジュールを含みます。必要な各バイトを照合して配置し、対象リリースの manifest と起動仕様を発行してください。
3. deployment/qwen4_gateway_entry.py （Gateway）、deployment/chat_ocr_entry.py --role front（Front）、deployment/chat_ocr_entry.py --role chat（Chat）を、それぞれログオン時に起動します。R518は同一Control配布の pythonw.exe を直接使用し、タスクの実行PIDと待受を同一に保ちます。Pythonの分離オプションは -I -S -B です。各エントリには --spec と --spec-sha256 が必要です。
4. 切替前に受付を保留し、未完了・結果不明、モデルの子プロセス、待受を確認します。--verify-only、保留中の待受、起動後の認証health、自動復帰のタスク照合を分けて検証します。旧サービスの終了を確認してから新サービスを有効化します。

公開ソースはレビュー用の配備原本を代替しません。特に deployment/qwen4-runtime.json、deployment/engine-scope.json、deployment/engine-owner のプロフィールと実引数、deployment/PAIR-IO-23/pair_auth.py、および deployment/asset-inventory のホスト依存の固定部品を、レビュー済みのローカル資産から補います。実データ、配備済みの署名・認証、ホスト識別子、採取証跡、モデルと上流バイナリは GitHub に載せません。不足や不一致がある場合は既存の起動ガードが停止します。

## 確認範囲

PC70のR518では3つのログオンタスク、タスクPIDと待受の一致、各プロセスのコンソールなし、Chat・Gateway・SecondBrainのhealth、OCR有効、自動復帰とSlack受信の継続を確認しました。PC73のContinueの実往復はPC70の先行配備で確認済みです。このPRの公開用設定の変更は、隔離した公開テストを対象とします。
