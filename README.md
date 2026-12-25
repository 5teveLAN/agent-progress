# agent-progress — AI 進度看板（Cline + opencode，唯讀）

一個本機小網頁：每個任務只看得到**提示詞 → 白話進度（進行中）→ 結果**，不顯示工具呼叫與指令輸出洗版面。
數據來自 Cline（桌面 app / team 子代理）與 opencode 的 session，唯讀、本機、Python stdlib。

## 執行

```sh
cd ~/.cline/data/workspaces/chat/agent-progress
python3 server.py                 # → http://127.0.0.1:8899
# 可選: python3 server.py --port 8899 --host 127.0.0.1
```

只需要 Python 3（stdlib，無第三方套件）。資料全部以唯讀開啟（SQLite `mode=ro`），
不寫回 Cline / opencode 任何檔案，也不讀 `secrets.json` / `providers.json`。

### 開機自動啟動（systemd user unit，選用）

```ini
# ~/.config/systemd/user/agent-progress.service
[Unit]
Description=agent-progress dashboard (Cline + opencode)
After=default.target

[Service]
ExecStart=/usr/bin/python3 %h/.cline/data/workspaces/chat/agent-progress/server.py
Restart=on-failure

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now agent-progress.service
systemctl --user status agent-progress.service
```

## 功能

> 讓 AI 跑指令時有個地方看它「現在弄完什麼、弄到哪裡」：Cline + opencode 的任務／session 總覽，唯讀、本機、Python stdlib。

**任務卡片（預設檢視，只留提示詞／進度／結果）**
- 一張卡片 = 一個任務：root session（你開的那個目標）＋底下的子 session（Cline `parent_session_id` /
  opencode `parent_id` 的子工作）收在一起，不再各占一張卡
- 卡片內容：狀態（執行中 / 完成 / 待命 / 失敗 / 已取消）、上次活動距今、模型、cwd、耗時、子工作數
- **提示詞**：第一個 user prompt（去掉 `<user_input>` 外殼，最多 800 字）
- **進度**（執行中才顯示）：取整個任務最新一句 assistant 文字（配合「進度回報規則」的「快好了／遇到問題…」），
  沒有文字時顯示「還在進行中…」
- **結果**（完成後顯示）：最後一則 AI 回覆的列點大綱；沒有列點結構時取前 1–2 句；root 還沒有輸出時改抓子工作的第一條
- 不顯示：工具呼叫、指令輸出、tools 數、花費、tokens、最後事件流（已移除右欄）
- 子工作 chips 仍保留（顯示子工作狀態的短標題）
- 點卡片開抽屜：提示詞 → 目前進度（執行中）或結果 → 子工作（N）→ 對話時間軸
- filter 列可切換「任務 / Sessions」兩種檢視，filter（活躍 24h / 進行中 / Cline / opencode / 全部）兩者共用

**Session 總覽（Sessions 檢視）**
- 狀態（執行中 / 完成 / 待命 / 失敗 / 已取消）、上次活動距今、模型、cwd、耗時
- **提示詞**（同任務卡片）
- **進度**（執行中）：最新一句 assistant 文字；完成後顯示大綱（`extract_outline()`：最多 5 條，從最後一則
  assistant 訊息的 markdown 標題／粗體小標／清單抽，略過表格與 code block、每條 96 字）
- 不顯示最後工具呼叫、tools/msgs 數、花費、tokens
- 篩選：活躍（24h）/ 進行中 / Cline / opencode / 全部；每 2 秒自動更新

**Session 抽屜**
- 點卡片打開：最上方是提示詞，接著「目前進度」（執行中）或「結果」（完成），下面最近 60 則訊息時間軸
- 時間軸**預設只顯示文字**（你的提示詞、AI 的進度句與答案）；`▶ 呼叫`／`◀ 結果` 等工具紀錄預設隱藏，
  可按抽屜右上角「顯示工具細節」切換
- 標題列只顯示來源＋模型，不顯示 session id

**團隊子任務**
- `teams.db` 的 `team_tasks` / `team_runs` → 待辦 / 進行中 / 卡住 / 完成 四欄板（team 被 cleanup 後為空，有 team 時自動出現）

**工程**
- 唯讀：SQLite `mode=ro`、不寫回、不讀 secrets；前端固定每 2 秒輪詢
- API：`/api/state`（`tasks[]` 與 `sessions[]` 多了 `prompt`、`progress` / `progress_text`、`progress_ts`）、
  `/api/session?source=cline|opencode&id=`
- `server.py`、`index.html`、`README.md`

## 資料來源

| 來源 | 檔案 | 讀什麼 |
|---|---|---|
| Cline | `~/.cline/data/db/sessions.db` | `sessions`（狀態、時間、team、metadata、prompt） |
| Cline | `~/.cline/data/sessions/<sid>/<sid>.messages.json` | 最後 assistant 文字／時間（做進度與結果）、工具數（依 mtime/size 快取） |
| Cline | `~/.cline/data/logs/hooks.jsonl` | 事件流（API 仍提供 `events[]`，畫面目前不顯示） |
| Cline | `~/.cline/data/db/teams.db` | `team_tasks` / `team_runs` |
| opencode | `~/.local/share/opencode/opencode.db` | `session_v2`、`session_message` |

## API

- `GET /` → `index.html`
- `GET /api/state` → `{generated_at, counts, tasks[], sessions[], teams[], events[], errors[]}`
  （`sessions[]` 每筆有 `prompt`、`progress_text`、`progress_ts`、`title`、`outline: string[]`，原有 `last_text` 仍保留；
  `tasks[]` 每筆是 `{id, source, title, prompt, status, progress, started_at, last_activity, elapsed_ms, model, cwd,
  cost, tokens_in, tokens_out, tool_count, session_count, subtasks[], result: {summary, bullets[]}}`；
  `counts` 多了 `tasks`、`tasks_running`）
- `GET /api/session?source=cline|opencode&id=<id>` → `{source, id, timeline[]}`

## 已知限制

- Cline 的資料格式沒有官方文件，Cline 改版後欄位可能變動（壞掉時卡片會顯示空白，不影響 Cline 本體）。
- 「進度」是規則式取最新一句 assistant 文字（`sentence_summary`，不是 LLM 摘要）；模型若不講進度句，
  只剩下工具呼叫時就顯示「還在進行中…」。若想要穩定的白話進度，請搭配 `~/Documents/Cline/Rules/progress-style.md`。
- 大綱是規則式抽取（markdown 標題／粗體／清單）不是 LLM 摘要；訊息沒有 markdown 結構時只取前幾句，
  還沒有結果時會顯示「還沒有結果…」。
- `last_text`（最新 assistant text，截斷 600 字）仍留在 `/api/state`，但卡片改成顯示進度／大綱；完整內容點卡片看時間軸。
- 抽屜時間軸預設隱藏 `▶ 呼叫`／`◀ 結果`，可按「顯示工具細節」展開；API 仍回傳完整 timeline。
- `hooks.jsonl` 很大（目前 ~355 MB），只讀尾巴做事件流；畫面已不顯示事件流，`events[]` 僅供 API 使用。
- opencode 狀態以最後一則 `session_message` 推斷：`idle` 再看 `idle_outcome`（`succeeded` → 完成、
  `interrupted` → 已取消、其餘 → 待命）；`user` / `assistant` → 執行中。
- 任務分組是「root session + parent 指向它的 session」；parent 已不在抓取範圍（最近 N 筆）內的 subagent
  不會被當成獨立任務列出。跨來源（同一個目標分別在 Cline 與 opencode 開）不會自動合併。
- 只監聽 127.0.0.1，沒有帳密；請勿改成 0.0.0.0 對外開放。
