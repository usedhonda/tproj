# T3 Code から送った MSG の返事を元のスレッドに戻す

**案①のサービス方式を推奨する。変更点は二つある。** T3 を実行する Mac ごとに固有のサービスを置き、返信の投入には公式 MCP の `t3_thread_send` を `mode: "queue"` で直接使う。利用者は「この件を相手に聞いて」で済み、ID の入力もコマンド操作も不要にする。配達先は送信時の **T3 環境とスレッド** に固定する。返事が来た時点で画面に出ている会話や最新の run は使わない。

これは設計案で、実装・実機試験は未実施。調査基準は [T3 Code v0.1.12][release]（`ca81b7b9`）、比較対象は 2026-12-18 時点で確認した [main][newdoc]（`429af4cf`）、MSG は tproj `c5fa1772`。以下の T3 の事実は明記した比較部分を除きタグのソースに基づく。

## 一往復の例

1. スレッド A の AI が `tproj-msg` で送信する。窓口は「送信 ID が m1、戻り先が環境 E のスレッド A」と記録して MSG に渡す。
2. 相手の AI は m1 に返信する。Hub は `in_reply_to=m1` を見て、当初の窓口に届ける。
3. 窓口は記録から E と A を復元する。A の次のターンに返信を入れ、A の履歴にそのメッセージが現れたら MSG に提示済みと報告する。

## 質問への誤回答を防ぐ

**質問待ちの CLI は版によって意味が変わる。** 例えば「この変更を適用しますか」という人宛ての質問に、別の AI から届いた「OK」を入れてはいけない。

| 状態 | v0.1.12 の `t3 thread send` | 窓口の動作方針 |
| --- | --- | --- |
| 空き | 通常は新しい run を開始 | 同じスレッドで開始し、受付結果を保存 |
| 作業中 | 後続ターンに積む。進行中のターンへ割り込まない | 同一スレッド内で順番に投入。別スレッドは並行して進める |
| 質問・承認待ち | `waiting` も active。ブロックしている run の後ろに積む。質問カードへの回答は別操作 | `pendingRequestCount > 0` なら窓口に保留。解消を再確認して送る。窓口からの回答・承認・割り込みは禁止 |
| 消失・アーカイブ | [存在しない宛先][delete]やアーカイブへの送信は失敗 | 削除確定時は失効。アーカイブ時は停止し、元の会話が再開した場合のみ期限内に再検査。別スレッドを作らない |

v0.1.12 の [CLI][send] は `mode: "queue"` 固定。[管理層][dispatch] が `queue_after_active` に変換し、[active の定義][active] と [キュー判定][queue] に従う。[`pendingRequestCount`][details] は未解決の要求総数で、実行を止める要求の数とは限らない。active な run がなければ要求が残っていても新規ターンが始まり得る。[質問への回答][respond] は `t3_pending_request` の `respond` で `requestId` と `answers` を渡す。[キューの保留][held]や作業ツリーの復旧待ちがあるため、受け付けた時点で開始時刻は保証できない。

[調査時の main の CLI][newcli] は送信前に質問を列挙する。回答できる単一の質問には本文を回答として渡し、通常の待機なし出力は `delivery: "answered"`。複数の質問や適合しない選択肢では[エラーになる][cli_new_test]。これはすべての承認要求への自動同意を意味しない。直前に `show` しても確認後の質問発生は防げない。[main の MCP 直接送信][ms] は、[明示した queue][newmcp] を質問への回答に変換しない。**本番の返送経路では CLI にフォールバックしない。** 確認と送信の間に質問が発生しても、窓口は質問に回答しない。更新時には CLI とサーバーを別々に識別し、対応を確認できない版では自動投入を止める。

## T3 の外部インターフェース

[`t3 serve`][serve] はブラウザを開かず環境を動かす。一つのサーバーが複数のプロジェクト・スレッドを扱い、[複数クライアントから同じ会話を見られる][client]。[CLI][cli] は選択した[データ領域（`--base-dir`）][baseroot]の稼働情報から接続先を決め、一時的な full-access セッションで HTTP の `/mcp` を呼び、終了時に破棄する。サーバーが停止している場合はエラーになる。[環境ごとの ID][env] と [既存スレッドの配置][placement] を前提に、窓口は T3 の実行環境側に置く。ノートから別の Mac のスレッドを表示した場合も同じ。

| 調査したコマンド | v0.1.12 の `--json` と用途 |
| --- | --- |
| [`t3 thread list --json`][list] | `--project` の既定は `.`。プロジェクト ID またはパスで解決し、ページを集約した配列を返す。各要素には `threadId, projectId, title, status, latestRunId` 等。subagent を除く。一覧の先頭や不在を現在地・削除の証拠にしない |
| [`t3 thread show <id> --json`][show] | `{thread, messages, error}`。既定は直近 10 件で `messages[]` は `role, runId, text`。[thread][detail] に `activeRunId, projectId, worktreePath, pendingRequestCount, archived` 等がある。直接の `cwd` と各メッセージの `messageId` はない |
| [`t3 thread send <id> - --json`][send] | [標準入力][stdin]を使える。待機なしでは `threadId, messageId, runId, status, delivery` と任意の `link, taskId`。[結果型][types] のうち通常は `started` または `queued`。これは T3 への受付 |
| [`send` に `--wait --json` を付加][finish] | `{threadId, runId, status, reply, error, output?}`。送信時の `messageId, delivery` を返す形式とは異なる。成功は終了値 0、[失敗・停止は 1、回答待ちは 2][hostdoc]。2 でも再送しない |

[`--wait`][wait] は投入した run の結果を追い、再起動後の継続先も待つ。送信前に空いていた場合には、条件に応じてバックグラウンド作業が起こす後続の run も追う。先行 run が人の回答を待っていて自分の run が進めない場合も再確認後に `waiting` で戻り得る。[上流のテスト][waittest] も参照。相手の MSG 返信を待つ機能ではない。元の AI が自分のターン内で次のターンの到着を同期的に待ち続けると進まない。送信後は独立作業を続けるかターンを終える。

[公式の外部 MCP][outside] には OAuth で接続する。ローカルの `/mcp` に接続先を固定し、導入時に必要な権限を承認する。読み取り専用では送れず、[許可モードが対象を下回ると拒否][gate]される。権限は複数プロジェクトに及ぶため窓口側でも送信先を絞る。[認証の有効期間は 30 日][authapi]。失効・取り消し時は自動送信を停止する。日常の操作で利用者に ID は求めない。

- [`t3_thread_send`][mcp] は省略時 `auto`。[プロバイダーの能力次第][auto] で進行中のターンに追加入力し得る。必ず `queue` を明示する。
- [`t3_thread_read`][read] は `thread, recentRuns, items` とページ情報を返す。[`t3_thread_wait(threadId, runId, timeoutMs)`][waitapi] は実行の状態を返す。タイムアウトは未配達の証拠にならない。[キューの照会][queueapi] と履歴の照合は下記の通り。

## どの窓口を使うか

| 案 | 相手に見える送り主と返信の仕分け | 費用と弱点 |
| --- | --- | --- |
| **① Mac 単位のサービス** | 架空のアドレス例は `t3-a` と `t3-b`。表示名は `t3` に揃えられるが、アドレスを表示する相手には違いが見える。本文の先頭には共有可能なプロジェクトと会話の短い別名だけを添える。元の MSG ID から会話を引く | 既存ペインと競合しない。対応表を失うと仕分け不能。サービス内でも会話ごとの操作制限が必要 |
| ② `project.cc` / `project.cdx` 配下に返信専用 endpoint | 役名を維持でき、元 endpoint 自体が会話を区別する | ペインと複数スレッドが併存。新規配送・候補・優先指定・ヘルス表示・連携先での再検証から専用 endpoint を除外し、tmux と別の配達処理が必要。プロジェクト所有 Mac と実行 Mac が異なると所有権も問題になる |
| ③ 組み込み MCP で専用 T3 中継スレッドに送る | [内部送信][mcp] は認証された呼び出し元から `senderThreadId` を記録。[履歴][item] で中継先自身の local な `user_message`、`createdBy=agent`、`creationSource=mcp`、送信元 ID を照合できる | 任意の MSG 宛先へ直接は届かない。中継スレッドで余分なモデル実行・待ち・再転送の危険が生じ、監視と MSG の登録サービスも残る。通常の往復には採用しない |

①でも同名サービスを両方に置くだけでは動かない。[参加者アドレスは一意][schema] で [登録先ホストは一つ][registration]。連携相手も [送信者の情報を保存][evidence] する。`service_id` は各 Mac 内で同じにできても、`participant_id` と `address` はホストごとに分ける。両画面から一方のサーバーだけを使うなら窓口も一つでよい。

**既存コードで確認したこと。** [連携テストの模擬 Hub][fo] を使い、A・B が同じ参加者 ID と同じアドレスで C の同じ宛先に送ると、2 件目は `identity_rejected` で拒否された。参加者 ID とアドレスを分けると両方が受理され、逆順の返信も B、A の元 endpoint に戻った。ただし通常のサービスは [新規送信先としても有効][ap] だった。したがって①にも返信専用の制限は必要。ここで検証した範囲は Hub 間までで、T3 への投入は含まない。

[新規宛先の選択][recipient] にはネイティブ会話や優先指定の例外があり、通常の [`_endpoint_for_send`][select] は未退役が複数なら `ambiguous_target`。②を採用するなら全経路で返信専用を先に除外する。スレッド削除時は退役し、退役済み ID の再登録はできない。新しい endpoint に古い返信を付け替えず、同一会話の再接続と削除後の新規作成を区別する必要がある。①・②とも T3 の作業中、質問待ち、削除時の対策は共通。

## 送り主の確認を二段階に分ける

**MSG が確認できるのは窓口まで。** [`identity.py`][caller] はペインの検証可能な祖先を要求し、共有 app-server だけでは会話を認定しない。これが T3 からの `whoami` で `agent ancestor absent` になり得る理由。既存の判定を緩めず、[Host.service][auth] が UID、登録トークン、アドレス、launchd のメイン PID とプロセス開始情報、登録世代を確認する。Host に接続するのはサービス本体だけにする。MSG と T3 の資格情報はサービスにだけ保管し、エージェントの環境やログに書き出さない。

**窓口は呼び出し元の T3 会話を別に確認する。** [`T3CODE_THREAD_ID`][port] は子ジョブにも引き継ぐ帰属情報。子プロセス自身が変更できる。[Claude][cq] と [Codex][xq] はどちらも実行中の追加入力に対応する。両プロバイダーとも T3 サーバーが起動を管理するが、固定の親子関係やコマンド文字列は保証されない。

- Claude では [SDK の query 環境][claude] に設定する。macOS では [プロセス起動用ラッパー][spawn] があり、[同一会話でも再利用・置換][reuse] がある。`claude --output-format stream-json` は観測の手がかりに留める。実際の引数は [SDK 側][clquery]にも依存し、固定の認証条件にはできない。
- Codex では [`codex app-server`][codex] を [T3 が起動][codexproc]し、複数会話で共有し得る。[スレッドごとの設定][shell] でシェルと対象の stdio MCP サーバーに渡す。共有 PID の環境から一意なスレッドを引けない。ネイティブ会話 ID と T3 の ID も区別する。

最小版では同一 OS ユーザー内の協調的な利用を前提とする。専用 Unix ソケットの [カーネル由来 PID・UID][peer]、開始時刻、実行ファイル、登録済み T3 サーバーまでの祖先とプロバイダーを確認する。送信時だけ環境変数を候補として、固定した環境から読み直した `threadId, projectId, providerInstanceId, activeRunId` と照合する。送信時は動作中の run を要求し、処理中に run が変わったら再検証する。作業場所は [`t3_project_list`][projectlist] で `projectId` を照合し、[`worktreePath` またはプロジェクトの `workspaceRoot`][cwd] と比べ、実パスの境界を確認する。照合できない場合や候補が一意に決まらない場合は拒否する。返信時は送信した run の終了を許す。

**同じ作業場所の実行中スレッドを完全には区別できない。** 両方の ID が有効なら、片方がもう一方の ID を名乗っても上の確認を通る場合がある。特に Codex の共有プロセスでは防ぎ切れない。送信元の表示はサービス名に保ち、他スレッドの受信箱閲覧や任意の親 ID への返信を許さない。[現行 MSG の信頼境界][trust] も同じ UID の悪意あるコードからの隔離は保証しない。

強い帰属が必須なら、T3 内で [認証済み MCP のスコープ][registry] から環境・スレッド・provider session を取得する専用ツールを追加し、宛先・本文ハッシュ・期限・一回限りの識別子に結び付けた証明を窓口で検証する。これは将来の T3 側変更である。標準の外部 MCP や任意の stdio ツールにはこの証明は付かない。組み込みの [`t3_thread_list`][current] は `currentThreadId` を返すが、外部クライアントでは `null` で、文字列を転送しても証明にはならない。内部の [Bearer トークン][conversation] をコピーしない。同じ UID の攻撃者まで想定する場合は署名鍵・窓口・T3 の権限と保存領域も OS レベルで分離する。

## 最小実装の順序

1. **窓口を登録する。** `extensions/messaging/external/t3/` に `enroll.py` と launchd サービス本体を追加する想定。[Muse の `service` / `register_participant`][enroll] を参考に、所有 Hub の `directory_import` と Host の `services` を使う。`unified/enrollment.py` は Mac 間の登録が主な役割。専用の `kind=t3`、書き込み可、明示的な `allowed_addresses`、固定の `binding_generation` とする。通常の再起動で世代を変えない。再登録・失効時は旧世代を引き継がない。
2. **新規着信を拒否する。** [`recipient.py:new_message_recipient`][recipient] の先頭で所有側の参加者が T3 サービスなら `no_recipient` を返す。`hub.py:_new_message_recipient` 経由の新規送信と `target_status` に共通適用し、通常の候補から外す。[連携受信の `federation.py:_accept_unlocked`][accept] でも優先指定の有無にかかわらず、ローカルの endpoint から所有者・種別を再取得し新規を拒否する。相手の自己申告や一覧非表示だけに頼らない。正規の返信は [`_authorize_reply_sender`][reply] と [`_reply_mailbox`][msgroute] を維持する。
3. **AI からの送信を台帳に記録する。** `tproj-msg` が呼ぶ [`unified/cli.py:main`][cli_msg] に設ける T3 用入口から窓口へ `whoami`、通常送信、当該会話で受けた MSG への返信だけを渡す。入口の選択に環境変数を使っても認証は窓口で行う。拒否時に他の身元で再試行しない。[`skill-msg/SKILL.md`][sh] の返信手順を活用し、相手の AI には元の MSG に対する `reply` を使わせる。`t3` への新規送信や本文の宛名だけでは戻らない。窓口は送信前に元の本文と表示用ラベルを検査し、[中継禁止等のポリシー][deny]を接頭辞で回避させない。窓口は [`host.py:submit`][submit] の前に下記の対応を永続化し、`service_send` / `service_reply` を呼ぶ。Mac 間の送信は既存の [遅延送信と照合][defer] を利用できる。Host への記録、Hub への登録、相手の受信を別々に扱う。
4. **返信を元の T3 会話に投入する。** 窓口が [`service_inbox`][inbox] をページ単位で読み、返信の保存とカーソル更新を同時に確定する。[`pending_only` で未処理分を再走査][tt]する。既に提示された行も返り得るため、カーソルを既読記録として使わない。次節の手順で T3 の受理と履歴を照合し、MSG に結果を返す。既存の tmux 貼り付け、`identity.py:bind_caller`、通常の `_endpoint_for_send` に T3 の例外を足さない。窓口停止中も既存ペインは利用可能にする。将来の実装時には対応する契約文書とテストも一緒に更新する。

### 返信と配達確認

- **送信前** に窓口が発行した `submission_id`（MSG の `message_id`）を主キーに、`host_id, binding_generation, sender_endpoint, environmentId, projectId, threadId, activeRunId`、相手、確定した本文とハッシュを保存する。送信のやり直しも同じ ID と内容に限る。新規だけでなく会話中の再返信にも毎回この行を作る。
- **返信時** は Hub が元の受取人の資格を検証し、[Mac 間でも元の sender endpoint の所有者][federated] に戻す。例えば A が送った `m1` と B が送った `m2` に同じ相手が逆順に返信しても、`in_reply_to=m2` なら B にだけ渡す。MSG の `thread_id` は MSG 内の会話 ID。重複排除は受信した返信自体の ID で行い、同じ親への異なる返信を消さない。親不明・世代違い・別会話からの返信要求は隔離する。
- **投入前** に期限、宛先、保存した環境とスレッドの組、プロジェクト、スレッドの状態を再検査する。質問中や環境停止中は期限内で再確認する。削除と一時的な接続不能・権限不足を区別する。投入可能になったら [`service_begin_present`][begin] で取消・失効との競合に勝った一件だけを `dispatching` にする。外部の本文は「他の AI からの返信」と明記し、窓口が付ける受信 ID を先頭に置き、内容を引用として渡す。利用者による承認や新たな操作権限として扱わない。
- **受付** は `t3_thread_send({threadId, message, mode: "queue", clientRequestId})` の応答で確認する。接続先は送信時の環境に固定。返された `threadId` を確認し、`messageId, runId, status, delivery` を保存する。`queued` はまだ履歴に見えないことがあり、`t3_queue` の list/read では `queuedRunId` と[長さ制限のある本文][vqueue]の印を補助的に確認できる。途中で編集・取消されたものを再投入しない。
- **提示** は `t3_thread_read` の履歴をページングし、対象スレッド自身の local な `user_message` の `sourceThreadId, messageId, runId` と受信の印・本文を照合してから [`service_receipt(state="presented")`][receipt] にする。継承履歴や最新の応答だけでは判定しない。これは会話への記録を表す。モデルが内容を理解したことや利用者の既読までは証明しない。必要なら同じ run の結果を別途追跡する。相手が実際に読んだ証拠が要る場合は、その返信内容も確認する。
- **応答喪失・再起動** に備え、投入前に返信ごとの[一意な `clientRequestId`][cmdid] と宛先・本文を固定する。[コマンド ID][command] と [メッセージ ID][message] は [認証セッションの名前空間][oauth] に依存する。まず履歴・キューと台帳を照合する。受付結果が失われた場合、本文の印だけで提示済みにせず、同じ認証セッション・同一要求に限り [同じキーによる再試行][replay] で元の結果を回収する。再認証後や CLI の再起動をまたぐ重複排除は保証できない。結果不明なら `uncertain` のまま調査し、別 ID で送り直さない。確定した削除は `stale_session`、不正な経路は `rejected` として理由を残す。分散処理全体での厳密な一度限りの配達は保証しない。

## 実装時の受入テスト 3 本

1. **並行・別 Mac・退役**　同じプロジェクトの 2 スレッドと別 Mac の 1 スレッドから同じ相手へ送る。逆順、同じ親への複数返信、重複通知、再返信、サービス再起動を混ぜ、正しいスレッドだけに各 1 件を確認する。削除・世代更新後は別会話に流さない。
2. **作業中・質問待ち・応答喪失**　Claude と Codex で、空き・実行中・質問中・確認直後の質問発生・承認待ちを検証する。回答 API 呼び出しゼロ、割り込みゼロ、`queued` 時の提示通知ゼロ。人が解消した後だけ履歴を照合する。投入直後の停止・再認証でも盲目的に再送しない。上流 2 版の CLI 差も固定する。
3. **本人確認・既存経路**　偽の環境変数だけの別プロセス、無関係な祖先、古い PID、別世代、他会話の親 ID を拒否する。同一ユーザー・同一作業場所・共有プロセスで残る偽装可能性は別に記録する。ローカルと連携先からの T3 宛て新規送信を拒否し、既存ペインへの通常配送・優先指定・従来の曖昧判定が変わらないことを確認する。

[release]: https://github.com/pingdotgg/t3code/releases/tag/v0.1.12
[newdoc]: https://github.com/pingdotgg/t3code/blob/429af4cfe0af86570983b4121f6763744017a58c/docs/user/outside-agents.md#L45-L60
[delete]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/OrchestratorMcpService.ts#L1485-L1503
[send]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/cli/thread.ts#L1005-L1045
[dispatch]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/orchestration-v2/ThreadManagementService.ts#L903-L1036
[active]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/orchestration-v2/CommandPolicy.ts#L147-L155
[queue]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/orchestration-v2/Orchestrator.ts#L8062-L8086
[details]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/OrchestratorMcpService.ts#L1068-L1106
[respond]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/toolkits/thread/handlers.ts#L248-L284
[held]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/orchestration-v2/Orchestrator.ts#L8111-L8122
[newcli]: https://github.com/pingdotgg/t3code/blob/429af4cfe0af86570983b4121f6763744017a58c/apps/server/src/cli/thread.ts#L1182-L1310
[cli_new_test]: https://github.com/pingdotgg/t3code/blob/429af4cfe0af86570983b4121f6763744017a58c/apps/server/src/cli/thread.test.ts#L329-L401
[ms]: https://github.com/pingdotgg/t3code/blob/429af4cfe0af86570983b4121f6763744017a58c/apps/server/src/mcp/OrchestratorMcpService.ts#L4251-L4306
[newmcp]: https://github.com/pingdotgg/t3code/blob/429af4cfe0af86570983b4121f6763744017a58c/apps/server/src/orchestration-v2/ThreadManagementService.ts#L976-L1030
[serve]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/cli/server.ts#L76-L93
[client]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/README.md#L34
[cli]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/cli/thread.ts#L248-L287
[baseroot]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/cli/config.ts#L319-L355
[env]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/threadAccess.ts#L64-L100
[placement]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/docs/user/remote-access.md#L181-L197
[list]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/cli/thread.ts#L880-L914
[show]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/cli/thread.ts#L1048-L1086
[detail]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/packages/contracts/src/orchestratorMcp.ts#L462-L505
[stdin]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/cli/thread.ts#L300-L311
[types]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/packages/contracts/src/orchestratorMcp.ts#L553-L583
[finish]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/cli/thread.ts#L733-L764
[hostdoc]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/docs/user/outside-agents.md#L159-L193
[wait]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/cli/thread.ts#L622-L717
[waittest]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/cli/thread.test.ts#L452-L483
[outside]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/docs/user/outside-agents.md#L28-L100
[gate]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/threadAccess.ts#L176-L190
[authapi]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/docs/user/outside-agents.md#L189-L193
[mcp]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/OrchestratorMcpService.ts#L3748-L3802
[auto]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/orchestration-v2/CommandPolicy.ts#L206-L244
[read]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/packages/contracts/src/orchestratorMcp.ts#L521-L550
[waitapi]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/packages/contracts/src/orchestratorMcp.ts#L585-L616
[queueapi]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/toolkits/thread/handlers.ts#L312-L345
[item]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/OrchestratorMcpService.ts#L1249-L1282
[schema]: ../../extensions/messaging/unified/hub.py#L51-L55
[registration]: ../../extensions/messaging/unified/hub.py#L440-L457
[evidence]: ../../extensions/messaging/unified/federation.py#L330-L350
[fo]: ../../extensions/messaging/tests/test-unified-federation.py#L14-L31
[ap]: ../../extensions/messaging/unified/hub.py#L505-L536
[recipient]: ../../extensions/messaging/unified/recipient.py#L141-L178
[select]: ../../extensions/messaging/unified/hub.py#L199-L206
[caller]: ../../extensions/messaging/unified/identity.py#L754-L830
[auth]: ../../extensions/messaging/unified/host.py#L647-L715
[port]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/preview/PortScanner.ts#L76-L80
[cq]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/orchestration-v2/Adapters/ClaudeAdapterV2.ts#L647-L654
[xq]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/orchestration-v2/Adapters/CodexAdapterV2.ts#L369-L375
[claude]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/orchestration-v2/Adapters/ClaudeAdapterV2.ts#L1726-L1740
[spawn]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/orchestration-v2/Adapters/ClaudeAdapterV2.ts#L429-L453
[reuse]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/orchestration-v2/Adapters/ClaudeAdapterV2.ts#L13618-L13656
[clquery]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/orchestration-v2/Adapters/ClaudeAdapterV2.ts#L1774-L1836
[codex]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/provider/codexLaunchArgs.ts#L15-L21
[codexproc]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/orchestration-v2/Adapters/CodexAdapterV2.ts#L1975-L2003
[shell]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/orchestration-v2/Adapters/CodexAdapterV2.ts#L1686-L1753
[peer]: ../../extensions/messaging/unified/identity.py#L43-L84
[projectlist]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/cli/thread.ts#L313-L326
[cwd]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/OrchestratorMcpService.ts#L1639-L1648
[trust]: ../../docs/reference/unified-messaging.md#L385-L426
[registry]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/McpSessionRegistry.ts#L121-L185
[current]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/OrchestratorMcpService.ts#L3615-L3622
[conversation]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/McpHttpServer.ts#L347-L356
[enroll]: ../../extensions/messaging/external/muse-mcp/enroll.py#L60-L160
[accept]: ../../extensions/messaging/unified/federation.py#L624-L687
[reply]: ../../extensions/messaging/unified/hub.py#L638-L711
[msgroute]: ../../extensions/messaging/unified/hub.py#L366-L393
[cli_msg]: ../../extensions/messaging/unified/cli.py#L194-L214
[sh]: ../../extensions/messaging/skill-msg/SKILL.md#L136-L149
[deny]: ../../extensions/messaging/unified/policy.py#L35-L58
[submit]: ../../extensions/messaging/unified/host.py#L736-L800
[defer]: ../../docs/reference/deferred-service-submissions.md#L1-L55
[inbox]: ../../extensions/messaging/unified/host.py#L1182-L1205
[tt]: ../../extensions/messaging/unified/hub.py#L721-L751
[federated]: ../../extensions/messaging/unified/federation.py#L469-L483
[begin]: ../../extensions/messaging/unified/hub.py#L1199-L1236
[vqueue]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/toolkits/thread/handlers.ts#L30-L43
[receipt]: ../../extensions/messaging/unified/hub.py#L1157-L1195
[cmdid]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/packages/contracts/src/orchestratorMcp.ts#L48-L58
[command]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/OrchestratorMcpService.ts#L836-L852
[message]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/mcp/OrchestratorMcpService.ts#L886-L900
[oauth]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/auth/McpOAuth.ts#L629-L647
[replay]: https://github.com/pingdotgg/t3code/blob/ca81b7b97a1c4b91e5ac25768d0f6629f37732fd/apps/server/src/orchestration-v2/Orchestrator.ts#L16487-L16531
