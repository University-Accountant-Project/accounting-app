# 本体の会計出力を使ったE2E確認

本体Worker・認証・ローカルD1と、実際の生成APIを通して検証する。本番DBは使わない。生成結果の検査器は実験専用であり、本体の品質ゲートではない。

実施結果は[2026年11月8日の報告](../../../docs/reports/accounting-export-e2e-2026-11-08.md)を参照する。書式は法政・学習院・早稲田の調査用コピー。別の大学向けの書式や最新版の公式書式を代用しているわけではない。

## 起動と実行

リポジトリのルートで、依存関係をインストールした後に実行する。Node 26のTypeScript実行・SQLite APIを使用する。ルートの `.env` に `OPENAI_API_KEY` が必要。`run` は実際に課金される生成を開始するため、通常のCIには含めない。

```sh
# 再実行時は、以前のDBや生成IDと混ざらない新しいパスを指定する。
export ACCOUNTING_E2E_ARTIFACT_DIR=experiments/llm-export/artifacts/e2e/new-run
node experiments/llm-export/e2e/check-lifecycle.mjs preflight
VITE_API_URL=http://127.0.0.1:8796 pnpm --filter web build
node experiments/llm-export/e2e/run-live.mjs prepare

# 別のターミナルで起動し、同じ環境変数を指定する。
pnpm --filter server exec wrangler dev --local \
  --config "$PWD/$ACCOUNTING_E2E_ARTIFACT_DIR/runtime/wrangler.json" \
  --persist-to "$PWD/$ACCOUNTING_E2E_ARTIFACT_DIR/runtime/state" \
  --ip 127.0.0.1 --port 8796

node experiments/llm-export/e2e/run-live.mjs seed
node experiments/llm-export/e2e/run-live.mjs run hosei
node experiments/llm-export/e2e/run-live.mjs run gakushuin
node experiments/llm-export/e2e/run-live.mjs run waseda
```

省略時の保存先は今回の `artifacts/e2e/2026-11-08/`。`prepare` と `seed` は既存データの再投入を拒否する。`run` は保存済みのリクエストIDがあれば同じ生成の取得を再開し、自動で別の課金リクエストを出さない。新しい試行を追加するときだけ別ラベルを付ける。

`preflight` はFiles APIへのGETだけで認証情報が使えるか確認する。生成は開始せず、キーや取得したファイル一覧は記録しない。隔離環境を準備済みの場合は、コピー済みのキーとルート `.env` の一致も確認する。モデルの利用可否や生成の成功までは確認しないため、認証エラーがあれば先に解消してから各大学の実行を始める。

```sh
node experiments/llm-export/e2e/run-live.mjs run hosei repeat
```

検証用ユーザー、団体、申請日時は合成fixtureとして投入する。収入・手入力支出・承認・精算は本体APIを使う。ブラウザで確認する場合は `http://127.0.0.1:8796/#/login` を開き、`hosei@e2e.example.test`、パスワード `Local-e2e-only-1108!` でログインできる。実在ユーザーの認証情報ではない。

入力JSONの取得では、Files APIが `user_data` の内容取得を拒否するため、モデルが使ったコンテナ内のコピーを読む。本体の完了ポーリングで入力が削除される前に照合を行う。既に削除された実行の再開には、保存済みの照合記録が必要になる。

## 出力の照合

```sh
python3 experiments/llm-export/e2e/verify-output.py \
  --strict \
  --university hosei \
  --input "$ACCOUNTING_E2E_ARTIFACT_DIR/hosei/baseline/input.json" \
  --workbook "$ACCOUNTING_E2E_ARTIFACT_DIR/hosei/baseline/生成ファイル.xlsx" \
  --source docs/references/hosei.synthetic.reference.xlsx \
  --report "$ACCOUNTING_E2E_ARTIFACT_DIR/hosei/baseline/verification.json"

python3 -m unittest discover -s experiments/llm-export/e2e -p 'test_*.py'
```

`--workbook` には実際にダウンロードされたファイル名を指定する。学習院・早稲田は大学キーと参照ファイルも切り替える。既存のレポートは上書きせず、新しいパスを使う。

集計額・費目・除外対象の混入に加え、`--strict` は表示される補足シートで元の取引IDと行を照合し、金額・日付・説明・立替メモなどが同じ行にそろっているかを検査する。元の書式についても図形・画像・入力規則を比較する。11月8日の判定を再現する場合は `--strict` を外す。数式は四則演算やSUMなどに限って計算する。印刷時の見え方とExcel実機での再計算は別途確認が必要。

## アクセス制御と後片付け

```sh
node experiments/llm-export/e2e/check-lifecycle.mjs inspect
node experiments/llm-export/e2e/check-lifecycle.mjs verify
node experiments/llm-export/e2e/check-lifecycle.mjs cleanup --execute-cleanup
```

`inspect` は読取専用。`verify` は既存の生成IDだけを使い、重複開始・未対応ファイル・認証と団体境界を確認する。新しい生成は開始しない。`cleanup` は記録を保存してから、この隔離DBにある検証用生成を閉じる。元のアップロード・コンテナ・応答が提供元で取得できなくなることまで確認する。

確認が終わったらWorkerを停止する。`runtime/.dev.vars` にコピーした実行キーは、後片付け後に削除してよい。入力JSON・応答・Excel・照合結果・閲覧用資料を含む派生物は、全体がGit対象外の `experiments/llm-export/artifacts/` に置く。
