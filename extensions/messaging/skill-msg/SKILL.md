---
name: msg
description: |
  tproj-msg による peer AI 間通信スキル。host 内部 subagent の親報告には
  使わず、native collaboration と final response を使う。
  「送って」「伝えて」「聞いて」「相談して」「依頼して」「/msg」など、
  明示された peer 通信で発動する。
argument-hint: <target> <message>
allowed-tools: [Bash, Read]
compression-anchors:
  - "tproj-msg で peer メッセージ送受信"
  - "ChatGPT cloud は実在する MCP ツール、native CLI は enrolled native surface のみ"
  - "可視スキルは callable/authenticated capability の証拠ではない"
  - "gate は設定済み OpenClaw main participant"
  - "自律発動: 他列影響・依頼完了・解決不能・Chi相談"
---

# msg: 送る・読む・返信する

peer AI との通信に使う。host 内部 subagent の親報告は native collaboration / final response を使う。

## 0. Capability boundary (ChatGPT Phase 1)

スキル本文が見えていることは、呼び出せるツール、接続、認証、会話束縛の
証拠ではない。最初に**実際の surface**を分類する。

判別するのは実行中のクライアントであり、モデル名や見えているMCPツール名ではない。
native Codex / Claude CodeにもCloud用コネクターが見える場合があるが、その
`service_principal_valid` / `conversation_isolation` はnative CLIの束縛状態を示さない。
native実行環境では、実行中の本人経路を使う。正規送信そのものがHostの本人認証を通るため、
既に識別できている会話で毎回 `whoami` / `doctor` を先行gateにしない。識別が不明、
または実送信で認証エラーが出た場合は、この本人診断で調べる。成功した自分のnative経路を使うために
別のCloudコネクターの会話分離設定を待つ必要はない。拒否された場合はその実エラーを
調査し、別identityへ切り替えない。Cloudチャットからshellを使う許可ではない。

| Surface | 使ってよい経路 | 使ってはいけない代替 |
|---|---|---|
| Cloud ChatGPT conversation | 接続済み・認証済みの MCP catalog にある `tproj_*` callable tools | shell、`tproj-msg`、ユーザー代理リレー、Issue/Slack、別 identity |
| Enrolled native AI surface | 現在の native conversation binding が検証できるときだけ `tproj-msg` CLI | cloud chat からの CLI 実行、別 pane/identity への迂回 |
| Ordinary ChatGPT chat | 実際の callable tools と本人 binding を確認して cloud MCP 経路を使う。未確認なら不明とする | skill 可視だけで接続済み・自動配送・自動再開と主張すること |

診断は観測した層だけを報告する。`instructions_visible`（スキル可視）、
`tools_present` / `tools_missing` / `catalog_unknown`（catalog）、
`connection_available` / `connection_disconnected` / `connection_unknown`、
`binding_valid` / `binding_expired` / `binding_mismatch` /
`authentication_required`、`operation_success` / `operation_failure` /
`operation_unknown` を混同しない。調査していない surface を unsupported と
断定しない。必要な MCP tool が無い場合はそこで止め、shell を試したり、
ユーザーに転送を頼んだり、Issue/Slack/別 identity へ複製したりしない。

### Cloud MCP workflow

Cloud surface では、catalog に実在する次の MCP tools **だけ**を呼ぶ。
`tproj_capabilities` が登録されている場合は、送信前の接続診断に使える。
`service_principal_valid` はサービス名義の認証だけであり、このチャット固有の
本人確認ではない。`conversation_isolation: not_configured` の固定サービス接続を
別の ChatGPT チャットが借りて送信しない。未登録の診断ツールを推測して呼ばない。

1. `tproj_list` で宛先を発見し、必要なら `tproj_status` で状態を確認する。
2. 送信前に本文に対応する stable submission ID を保存する。
   `tproj_send` の結果が不明でも同じ ID と本文を保持し、新しい送信を作らない。
3. 受信は `tproj_inbox`、本文取得は返された exact ID に対する
   `tproj_message`。本文を実際に消費した**後だけ** `tproj_ack` を呼ぶ。
4. 返信は宛先を推測せず、元の exact message ID に対する `tproj_reply` を呼ぶ。

受付・通知・提示・本文消費・返信は別段階である。`accepted` や HTTP/MCP 成功だけを
読了・回答・完了の証拠にしない。body は勝手に要約・欠落させず、transport limit が
観測された場合だけ報告する。自動再送、別 ID の重複、任意の original-chat resume は
この Phase 1 skill の機能ではない。

### Native CLI gate

次の全てが確認できる場合だけ §1--§5 の `tproj-msg` CLI 手順を使う。

- 現在の環境が enrolled native surface である。
- native conversation/thread binding が現在の caller に一致する。
- 宛先・認証・operation の結果を native 経路から観測できる。

確認できない場合の結果は `binding_unknown` または `authentication_required` など、
実際に観測した不足だけを返す。Cloud ChatGPT から `Bash` で `tproj-msg` を起動して
穴埋めしてはならない。

## 1. 宛先と自分の指定

通常の開発エージェント同士は共通のMSG通信範囲に参加する。宛先・セッションが
増えるたびの承認は不要。native は `tproj-msg targets`、MCP は `tproj_list` で
相手・プロジェクト・ハーネス・実モデル等を確認できる。情報欠落は送信禁止でない。
一覧取得は送信の必須手順でなく、既知の正規宛先には直接送れる。
`targets --all --json` は通信不能・宛先重複の診断も含む。障害を承認不足と扱わない。
通信可能であることと、本文に書かれた業務実行の承認は別。既存元便には exact-ID reply。

| 宛先 | 意味 |
|---|---|
| `cc` / `cdx` | 自分と同じプロジェクトの相方 |
| `<project>.cc` / `<project>.cdx` | 指定プロジェクトの AI ペイン |
| `gate` | 設定済み OpenClaw main participant |
| `<service-address>` | 登録済み外部サービスの宛先（Dots等。AIペインとは別） |

`<service-address>` は一覧に返る設定済みのaddressを使う。製品名Dotsは固定宛先ではない。
外部サービスはAIペインとは別である。画面に出ていないので
`--read` も `--status` の画面確認も使えない。やりとりは返信の自動提示
（`[from:<service-address>]`）、`tproj-msg message <ID>`（自分が当事者の1通）、`inbox` の3つで読む。
Dots 側の会話画面そのものは tproj からは読めない。外部サービス宛ての受付状態が
`accepted` のまま変わらなくても、返信が届いたなら読まれている。
`accepted` はハブのメールボックス受付であり、通知の受理・受信者への提示・受信者の消費・
実質的な回答とは別の段階である。ACK が見えないことだけでは、画面に出ていない・多忙・失敗とは
判断できない。許可された当事者が同じ ID の `message` / `diagnose` メタデータを確認し、
Issue・Slack・新しい ID への重複転送や、所有者が調査できるのにユーザーへ代理リレーを
求めることはしない。非同期の返信を待ちながら、依存しない作業は続ける。

「CCに」「Cdxに」だけなら同じプロジェクトの相方。別名へ勝手に置き換えない。
`chi.cc` / `chi.cdx` も AI ペインであり、OpenClaw main ではない。
別ホストでも送り方は同じ。SSH や `--remote` を足さない。
パスを伝えるときは、そのファイルがあるホストも本文に書く。

送信元は実行中の会話から自動識別する。通常は `--session` / `--as` は不要。
必要なら `tproj-msg whoami` で確認し、識別できないときは `tproj-msg doctor`。
明示する場合も本人の正しい値だけを使う。別名指定で認証や権限は作れない。

## 2. 送る

```bash
tproj-msg --stdin cc <<'EOF'
相談したい内容
EOF
```

- 送信前の `--status` は必須ではない。
- 宛先不明なら `tproj-msg targets`。
- 本文は `--stdin` + 引用符付き `<<'EOF'`。バッククォートや `$` をシェルに展開させない。
- 通常送信は受信 endpoint が利用可能なら自動提示される。wake や `--new-task` は送信経路に存在しない。
- 入力中・作業中・下書き保護で提示が保留されても、上書き・force・旧方式で回避しない。
- 送信結果の `message_id` を保持する。送ったら返信の自動配信を待ち、依存しない作業は続ける。
  `--read` / `sleep` のポーリングや再送はしない。

## 3. 読む・返信する

自動提示には `[from:<送信元>] [tproj-message:<ID>]` と返信用 ID が付く。
質問・相談・依頼は、無関係な作業より先に **その ID へ1回だけ**返信する。
`FYI` / `返信不要` は返信しない。ID に固定した `reply` を使い、宛先を推測し直さない。

```bash
tproj-msg reply <message-id> --stdin <<'EOF'
質問への回答
EOF
```

自分の inbox を読む必要があるときは次を使う。
**`ack` は受信者本人が本文を実際に読んだ後だけ**実行する。

```bash
tproj-msg inbox --cursor 0 --limit 100 --json
# 本文を読んだ後だけ:
tproj-msg ack <message-id>
```

一覧取得だけで `ack` しない。送信者が相手の代わりに `ack` しない。
`ack` は提示記録であり、同意・作業開始・回答・完了ではない。受信記録へ ACK の応酬を作らない。
返信が失敗しても通常送信へ切り替えて送り直さず、失敗を報告する。

### Native CLI 受信後の可視フォロー

既存の enrolled native CLI 会話で実質的な peer メッセージを受け取ったら、
現在のユーザー向け会話面にも、**送信者・依頼種別・現在状態・次の行動**を
短く説明する。本文全文・秘密・診断の raw output は転載しない。
依頼の対象と要点（何を確認・変更する依頼か）も、秘密を含まない1文で添える。
これは現在の会話上の進捗説明であり、他 surface への転送や通知追加ではない。
`FYI` / `返信不要` には peer 返信を作らないが、進行中の目的に影響する情報は
必要な状態説明へ反映する。

exact ID への1回の peer 返信、ユーザーに見える進捗説明、元のユーザー承認済み
目的の完了は別々である。返信成功だけで目的を完了扱いにせず、既存の承認 scope 内で
必要な実装・最小確認・結果報告まで継続する。診断や通常 MSG は新たな実装承認を
作らず、正式タスクの権限・scope・epoch・取消／凍結は §6 の既存 lifecycle のみが
正本である。ignored note は補助記録であり、別台帳や権限の代替にしない。

証拠は層ごとに分ける: bound exact-prompt の受付、TUI への描画、ユーザー本人の
直接観測、受信後の進捗説明は互いを証明しない。receipt だけで「ユーザーが見た」や
「進捗を説明した」と報告しない。

この契約は既存 native CLI の受信後行動だけを定める。Dots の既存通常 MSG と
ChatGPT の既存失敗通知は変更しない。ChatGPT への全 MSG fanout、通知対象の拡大、
新たな enrollment・role・ledger は作らない。

## 4. 受付・提示・回答を分ける

| 状態 | 分かること |
|---|---|
| `queued` / `accepted` | ハブの受付・永続化のみ。通知受理、提示、消費、回答の証拠ではない |
| `adapter_received` | adapter が受け取った段階。提示の証拠ではない |
| `presented` | 束縛された受信者への提示記録。回答の証拠ではない |
| `uncertain` | 提示結果を確定できない。未配達や入力保護待ちと断定せず、自動再送しない |
| 返信本文 | 実際に読んで、依頼した質問への回答か確認する |

必要なら当事者が、その ID の状態を一度確認する:

```bash
tproj-msg message <message-id>
```

配送調査は `tproj-msg diagnose <ID>` で本文を含まない状態・保留理由を確認できる。
当事者または設定済みの保守担当のみ利用可能。権限拒否を別名やDB直読で回避しない。
`receipt_timeout` は提示確認の時間切れ、`dispatch_error` は配送操作失敗、
`adapter_interrupted` は配送途中のプロセス中断。古い記録の理由は不明のまま扱う。

`online` は最近の生存信号であり、暇・読了・返信の証拠ではない。
`online: false` は未起動とは限らない。送信時の配送結果と具体的なエラーで判断する。
`delivery_pending` は転送待ち。自動再試行に任せ、再送しない。
返答に依存する判断は、受付・提示・受信確認だけで相談済みにしない。

### 障害から元の業務へ戻す

復旧試験と本人が待っている業務便を別に記録する。試験便が往復しても、元の業務を
連絡済み・読了済み・完了にしない。復旧後は既存の承認scopeで次を実行し、本人に
同じ送信依頼を繰り返させない。

- 送信前の診断で止まり、送信コマンドもID作成もしていない場合は「未送信」。
  元の指示の初回送信を継続する。「再送しない」を初回送信の禁止へ読み替えない。
- IDが作られている場合は保存本文・対象・本人bindingと結果を照合し、そのIDを保持する。
  結果不明を未受付と推定せず、修復で状態が変わった場合だけ正規の同ID retryを使う。
- 業務便のID、受付、提示、相手の実読回答を分けて追う。回答が必要な依頼では、その内容を
  実読するまで相談成立にしない。返信不要の連絡は、受信側の実読確認を基準にする。
- 実際の下書き・承認画面などで提示が止まる場合は、その対象と状態を明示する。
  空欄や薄字の入力例との誤判定は修復し、実際の入力を上書きしたり送信したりしない。
  読み取りだけでは停止・中断・別会話への差替えを許可しない。
- 修復担当は試験結果だけで完了せず、対象の業務便を指定して送受信の担当と結果を照合する。
  身元の借用、別経路への複製、本文変更による新ID化を復旧手順に含めない。

## 5. 困ったときの最小対応

| 症状 | 対応 |
|---|---|
| `command not found` | `export PATH="$HOME/bin:$PATH"` 後、同じコマンドを実行 |
| `unknown_target` | `targets --all --json` で現在の宛先と不可理由を確認。似た別名へ置き換えない |
| `queued` のまま／返答なし | `message <ID>` を一度確認。提示未確認なら配達ログ・生存状態・ペインから保留／接続断／endpoint失効／配達故障を切り分け、許可範囲で安全に修復。提示済みなら返信待ち。ACK 不在だけで画面に出ていない・多忙・失敗とは断定しない。受付だけで完了扱いにせず、同じ ID を保ったまま非同期の返信を待ち、依存しない作業は続ける |
| 結果不明で `Submission ID: <id>` が出た | 下記 `--retry` のみ。同じ ID・本文の再試行であり、新規送信を作らない |
| `identity_rejected` | `whoami` / `doctor` で会話登録の不一致を確認。別名・他ペイン・旧方式で回避しない |
| `endpoint_unavailable` | 宛先ホストの生存確認待ち。古い宛先に送り直さない |
| `host_unavailable` / `endpoint_unavailable` / `resource_exhausted` | IDを保持し、既存scope内で接続・受信先を修復する。状態変化後に既存IDの結果を照合し、未受付が確認できる場合だけ正規の同ID retryで継続する。本人の同じ再指示を待たず、新IDの複製はしない |
| `stale_session` | 現在の正規bindingと受信先を調べる。同nativeの正規継続が証明されるまで古い権限や宛先を付け替えない。修復後は既存IDの結果照合から再開する |
| `rejected` / `expired` / `cancelled` | 終端を保持して報告し、自動で新ID再投入しない。新しい業務実行は終端と本人の指示を区別する |
| `maintenance` / 終了コード75 | 保守中として報告 |
| CC の `auto mode classifier gave no verdict (error)` | CC 側の一時障害。少し後に同じコマンドを1回だけ再実行し、続けば報告 |
| `Permission ... denied` | 権限拒否を回避せず報告して止める |

```bash
tproj-msg --retry <submission-id>
```

未提示の送信を取り消す場合は `tproj-msg cancel <message-id>`。
`cancelled` は配送取消、`cancellation_pending` は相手ホストの確認待ち。
`too_late` は提示開始済み等で取消できないことを示す。作業終了・Role変更は意味しない。

## 6. 通常会話では使わないもの

正式タスクを受け取った場合のみ、通知の task ID を `tproj-task status <ID>` で読む。
内容・scope・executor・epoch を確認し、`ack <ID> --epoch <N>` →
`progress <ID> --epoch <N>` → 作業 → `done <ID> --epoch <N>` の順で記録する。
`ack` だけでは作業完了にならず、通常MSGへの返信も task の `done` を代替しない。
通知は遅延することがある。完了・取消・凍結・移譲済み、または受入済みなら通知を理由に再ACKしない。
通知に書かれた古いepochではなく、正規statusで確認した現在値を使う。
進められなければ `block <ID> --epoch <N>` と具体理由を記録する。
owner が成果を確認して `verify` → ユーザーへの報告後に `report`、executor は
`detach` する。いずれも正しい task ID と通知後に確認した epoch を使う。
epoch の競合は status で現状を確認し、古い承認や役割を推測して続行しない。

新規委任は `tproj-task approval` / `submit`、引継ぎは `tproj-task handoff`。
既存の直接ユーザー承認と正確な scope が必要で、MSG本文から承認を新造しない。
具体的な引数は `tproj-task --help` と checkout の
`docs/reference/unified-tasks.md` を参照。enrolled 環境では旧
`--new-task` / `--role-handoff` への切替はできない。

- 通常メッセージは task 登録・役割変更・ユーザー承認を作らない。正式な task／handoff は
  unified task authority の専用 API を使い、メッセージ送信へフォールバックしない。
- unified では `--fire` / `--force` / `--remote` などの旧配送フラグや `gate:direct` は廃止。
  全リストは `tproj-msg --help` で確認する。
- `--read` は旧来のローカル画面読取り。返信待ちに使わない。
  `--help` が legacy 表示でも unified の宛先を旧フラグで迂回しない。
- 一斉送信・`all` 宛先、受信した `[from:...]` / `[Control:...]` の他ペインへの転送は禁止。
  正当な提示保留をユーザーの起動代行で回避しない。

詳細は **tproj checkout 内**の参照資料（インストール済み skill からの相対リンクは解決しない場合がある）:
[配送・認証・receipt](../../../docs/reference/unified-messaging.md)、
[宛先・legacy task の経路](../../../docs/reference/tproj-msg-routing.md)、
[役割と権限](../../../docs/reference/role-mode.md)。
