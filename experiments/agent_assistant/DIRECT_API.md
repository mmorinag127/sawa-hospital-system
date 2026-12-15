# 専用画面から既存の業務APIを使う

既定は隔離試用。通常業務専用の単一プロセスで実行する場合だけ
`SAWA_ASSISTANT_MODE=direct` を設定する。既存の認証付き Next プロキシと
Portal の担当者・業務権限検査を引き続き使う。既存のプロキシ設定、Portal 認証設定、
モデル設定に加え、次の値を実行環境で設定する。

- `SAWA_ASSISTANT_HOSPITAL_URL` は /orders などの前のベースURL
- `SAWA_ASSISTANT_SHIFT_URL` は /planning などの前のベースURL
- `SAWA_ASSISTANT_SCHOOL_LUNCH_URL` は /api/school-lunch の前のベースURL
- `SAWA_ASSISTANT_STATE_DIR` は専用の永続ディスク上の既存絶対パス

接続先は同じ環境で利用者のPortal Bearerを検証するHTTPSの業務APIに限定する。
開発時だけループバックHTTPも利用可能。別の認証方式が必要なサービスには接続しない。
試用台帳と共有しない。履歴DB・添付・帳票は指定先の direct 配下に保持する。
SQLite のため複数レプリカや一時ディスクには適用しない。初期月額上限は0。
プロセスは experiments.agent_assistant.runtime を起動する。業務別の
Python環境、原本セット、業務DB、OCRモデルをアシスタント側に同梱する必要はない。

開始時に対象と事前の保存操作を確認する。確定は従来の承認画面から行う。
停止は以後の依頼処理を止める。送信済みのジョブと保存内容は各業務側で確認する。
試用コピーへの復元と仮設定は使用できない。結果不明の書き込みは自動再送しない。
