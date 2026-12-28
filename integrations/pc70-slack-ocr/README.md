# PC70 Slack OCR受信ホスト

PC70で稼働するSlack OCR受信ホストの、LocalLLM_Client由来の実装をまとめています。ServerのQwen4 Gateway、Front、Chatとは別プロセスで、常時稼働する受信はPC70の1個体です。

1. 既存チャンネルでLocalBrainにメンションした画像付き投稿を受理します。ワークスペース、チャンネル、アプリを設定で限定します。
2. Windows AppContainer内のローカルOCR Workerが画像を読み取ります。OCR Workerには通信能力を与えません。
3. 受信ホストがループバックHTTPSと相互TLSでServerの専用入口へ接続し、Qwen4がOCR結果を補正します。
4. 元のSlackスレッドにファイルを返します。既定はHTMLで、Markdown指定とHTMLを作れない場合のMarkdownへの切替に対応します。明示指定があれば構造化結果のJSONと、表を抽出できたときのCSVを添付します。受付と配送の状態はSQLiteに保持し、重複イベントや結果不明の配送を再送しません。

PC73のBridgeやDM、Slack承認画面の配備はこの構成の対象外です。既存のSlackアプリの app_mention 購読と、app_mentions:read、channels:read、chat:write、files:read、files:write を使用します。

## ビルド

稼働中のR470受信ホストのソースを表すため、overlay/ にPC70で使うSlack・OCR・相互TLSのソースと、同一のClientHostをビルドする共有差分を収録しています。変更していない共通Clientコードは、source-manifest.json が固定するLocalLLM_Clientのコミット 68a078bf6cc8f83dc6ff65700bf394a326494485 から読みます。現在のClientの作業ツリー、未コミットの差分、別のディレクトリにある発行済みバイナリをビルド入力にはしません。

Windowsの .NET 10 SDK と Python 3.12を使用します。LocalLLM_Clientのローカルクローンへのパスと、新規の組立先を指定してください。以下はServerリポジトリのルートから実行する例です。

~~~powershell
python integrations/pc70-slack-ocr/assemble.py --client-repo ../LocalLLM_Client --output ./build/pc70-slack-ocr
dotnet build ./build/pc70-slack-ocr/dotnet/LocalBrain.ClientHost/LocalBrain.ClientHost.csproj -c Release
dotnet run --project ./build/pc70-slack-ocr/dotnet/PC70ReceiverFixture/PC70.ReceiverTests.csproj -c Release
~~~

assemble.py は152件の入力ファイルをSHA-256で照合し、新しいディレクトリにだけ書き出します。テストではSlack APIと推論を代役にし、HTTPSのループバック接続先検査、5種の返却形式、元スレッド、重複拒否、配送結果不明時の再送抑止を確認します。

## 配備の入力

- slack-config.example.json は既定で無効です。実際の許可チャンネル、アプリとBotの資格ファイル、件数を管理する状態ディレクトリは運用者が本人専用領域で設定します。
- LOCALBRAIN_CLIENT_CONFIG はClientHostのローカル設定を指定します。GatewayのHTTPS名と専用ポートはServerのFront・証明書と対応させます。PC70経路のポートは28444で、ソケット接続はIPv4ループバックに限定されます。クライアント鍵はOSの本人用証明書ストア、相互検証用のピンとCAは本人用の LocalBrain-Slack-PC70/pins.json で管理します。
- LOCALBRAIN_OCR_CONFIG はOCR Worker、Python、OCRモデル、資産のハッシュ目録と保護された作業ディレクトリを指定します。OCR Workerのソースと配布物の参考目録を overlay/tools/ocr/ に収録しています。
- 配備時の実入口は localbrain slack serve --config に保護されたSlack設定を付けて使用します。既存の受信経路と排他、アクセス権と資格情報を先に照合します。

実設定、証明書、発行済みバイナリ、OCRモデル、テスト画像、Slackの投稿・配信状態、ログはGitHubに含めていません。本変更はソースの同期であり、PC70やPC73への再配備を伴いません。
