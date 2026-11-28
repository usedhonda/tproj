---
name: handoff
description: >-
  CC/Cdx間の会話をhandoffで引き継ぐ。引継ぎメモ保存、相手への連絡、Main変更と確認をまとめて行う。
  「handoff」「引き継いで」「CCへ引継ぎ」「Cdxへ引継ぎ」で使う。
  「handoff read」「引継ぎを読んで」は保存済みメモを読むだけで、Mainを変更しない。
  この機能の設計・実装相談自体を実際の引継ぎとして実行しない。
allowed-tools: [Bash, Read, Write, Edit]
---

# handoff

CCもCdxも通常は `handoff` の一言。CCの `/handoff`、Cdxの `$handoff` も同じ手順。
宛先省略時は、現在の実行側の反対へ渡す。現在のMain表示だけから送信側を推定しない。
相手への新しい作業委任や新agent作成ではなく、現在の会話と承認済みscopeの継続。

## 送る側

1. 現在のproject root、現在の実行側、既存相手の正規addressを確認する。
   宛先指定があればそれを使う。省略時はCC→Cdx、Cdx→CC。同じprojectを対象とし、
   peer不在や通信障害でも先にメモを作る。実行側が不明な場合だけ宛先を一度確認する。
2. `tproj-role --json --project <root>` でMode/Main/epochを記録する。
3. **Role変更・通知より先にファイルを保存する。** `<root>/.local/handoff/` に
   `<UTC timestamp>-<from>-to-<to>.md` を一意な名前で保存し、同じ内容の
   `latest-cc.md` または `latest-cdx.md` を一時ファイルからrenameして更新する。
   過去のメモは消さず、latestだけを差し替える。途中の失敗でも保存済みメモを残す。
4. 次の内容を簡潔に書く。会話ログや秘密を転載しない。
   - From/To: 正規project.role、作成日時、project root/実作業worktree
   - 本人の依頼・承認元、目的、対象scope、禁止事項・未採用案
   - 現在地、branch/commit、未commit差分、実行中の処理・既存task/Goal
   - 実施済み検証と結果、未検証・未解決、次に行う具体的な一手
   - Before: Mode/Main/epoch、handoff status（最初は`prepared`）
5. Modeを維持し、`tproj-role main <to> --project <root>` でMainを変更する。
   同じrootを明示して再読し、実際の結果をメモへ追記する。
   Roleは編集権限や本人承認を作る仕組みではなく、継続scopeを変更しない。
6. `msg`スキルで既存相手へ一通送る。メモの正確なpath、要点、Role読戻し結果、
   失敗した工程があればその状態を記す。native Cdxは自身のsession/addressを明示する。
   相手には「メモを読んで一度受領返信。次の本人入力から主会話を継続」と伝える。
   通知が失敗してもMain変更やファイルを自動で巻き戻さない。送信結果不明なら
   元submission IDを保存し、新IDの重複送信や手動pollはしない。
7. メモへ各工程を分けて記録し、latestにも反映する。
   `prepared / role changed|failed / notice queued|failed|unknown / receiver acknowledged|unconfirmed`。
   受付だけで相手の読了としない。Role変更失敗でも通知を試み、通知失敗でも
   保存済みメモとRole結果を報告する。承認境界や実際の同資源競合は維持する。

## 受ける側 / `handoff read`

- 通知された正確なメモを読む。通知が来なかった場合も、現在projectの
  `.local/handoff/latest-cc.md`（CC）または`latest-cdx.md`（Cdx）が固定の入口。
  ユーザーが `handoff read` / 「引継ぎを読んで」「引継ぎから続けて」と言えばここを読む。
- From/To、project、現在のRole/epochとメモの状態を照合する。メモの存在だけで
  古いhandoffを再実行したりMainを戻したり、新しい権限・scopeを推定しない。
- メモがなければ未発見と報告し、内容を捏造しない。記載済みの成功した重い検証は
  繰り返さず、現在の差分と次の判断に必要な状態だけ確認する。
- 通知で受けた場合は元IDへ一度受領返信。ファイルだけで回収した場合も
  `.local/handoff/` の同メモとlatestへ受領状態を残し、MSGが使えなければその旨を報告する。
- 次の本人直接入力で引継ぎの内容を用いて継続する。自動的な新規task作成や再送は行わない。

## 本人への短い報告

「保存済み / Main変更済み / 通知受付済み / 相手読了済み」を実態どおり分ける。
失敗時は未完の工程と固定入口だけを示し、同じ引継ぎ指示を再入力させない。
