# Swarm Agent Engineering 設計草案（Freehand）

> 狀態：規劃草案，尚未實作。這份文件描述如何在**不改 Freehand 核心 agent loop** 的前提下，建立
> Top → Manager → Engineering Team 的多層 agent 流程，以及各方案的取捨。

## 1. 目標

使用者只下一個指示，系統便自動把任務交給 top agent，由它啟動 managers，再由 managers 啟動
engineering team。每一層只做自己範圍內的工作，並且：

- 每個節點有獨立的 context window，不把整份對話或所有檔案塞進單一節點。
- 子節點只往上一層回報；完整過程留在該節點自己的 session / log，不直接倒進父節點。
- 層與層之間以檔案交接：`spec.md`、`handoff.md`、`review.md`、`report.md`、`plan.json` 等。
- 實作與審核分離：engineering team 中一個 agent 負責寫程式與跑驗證，另一個 agent 負責審核。
- 整個流程可追蹤、可取消、可計費、可重跑，且不污染使用者的 git history。

## 2. 為什麼不直接加進 Freehand 核心

Freehand 的設計原則是「把決定權留給模型」：模型只看到很短的行為描述和一個 `bash` 工具，自己決定
要用什麼流程、什麼工具、什麼 context。`AGENTS.md` 與 `CONTRIBUTING.md` 也明確排除：

- 內建 sub-agent 工具
- plan mode、todo tool
- 自動 compaction、approval prompt
- 替模型預設一套固定組織架構

因此把 swarm 做進 `runtime/agent.py` 會同時碰到兩個問題：

1. 直接違反 repo 的設計規則與 `AGENTS.md`。
2. 會改變模型看到的工具描述、系統提示或 context block，屬於 model-facing 變更，需要事先同意與
   benchmark 證據，且可能影響 Freehand 現有的 benchmark 比較基準。

Freehand 本身已經提供完成這件事所需的原始材料：

- `freehand -p --json`：headless 執行一個獨立 session。
- 每個 session 有獨立的 `transcript.json`、`log/journal.jsonl`、`trace/<id>/`。
- `--json` 的 `result` 事件包含 `session`、`model`，以及 `usage` 的 `model_calls`、
  `tool_calls`、`input_tokens`、`cached_tokens`、`cache_write_tokens`、`output_tokens`、
  `cost_usd`。
- git worktree、`freehand sessions`、`freehand trace <id>` 等既有能力。

因此推薦把 swarm 做成**使用者層級的全域 skill + 編排腳本**，而不是核心功能。

## 3. 推薦架構

### 3.1 安裝形式

把整套流程打包成一個全域 skill，透過已完成的 skill zip 匯入功能安裝：

```text
~/.freehand/skills/swarm-engineering/
  SKILL.md
  scripts/
    swarm.py                 # 編排器，不直接呼叫模型 API，只叫 freehand CLI
  templates/
    brief.md
    plan.json
    spec.md
    handoff.md
    review.md
    report.md
```

另外可提供全域指令 `~/.freehand/commands/swarm.md`，讓使用者在對話中輸入：

```text
/swarm <task>
```

這個指令會把「使用 swarm-engineering skill 執行此任務」的訊息送給目前 session，由目前 session
的模型扮演 top agent；top agent 透過 bash 呼叫 `scripts/swarm.py` 啟動 manager 與 engineering
team。也可以再做一個獨立的 shell wrapper（例如 `freehand-swarm "<task>"`），由它自己建立新的
top-level headless session，見第 8 節的比較。

### 3.2 節點都是真正的 Freehand session

編排器對每一個角色啟動一個新的 headless session：

```bash
cd <role-workdir>
freehand -p - --json < <role-prompt-file>
```

- 每個節點都是新的 `freehand -p` session，因此有獨立 context、獨立 transcript、獨立
  session id 與 trace。
- 角色提示、任務、spec、handoff 路徑由編排器透過 stdin 傳入，不靠在命令列塞長文字。
- 編排器解析 `--json` 的結果事件，收集 session id、token、成本、耗時與狀態。
- 不使用 `-c` 或 `--resume` 啟動子節點，避免子節點互相污染 session 狀態。

若某個節點需要多輪工作，仍由該節點自己的 Freehand turn 完成；它對外的溝通必須透過檔案與最後摘要。

## 4. 階層、責任與回報規則

### Top agent

- 輸入：`brief.md`、少量 repo 結構資訊。
- 產出：`plan.json` / `plan.md`、manager 分工、整體驗收標準。
- 啟動 manager nodes。
- 只讀 manager 回報的 `handoff.md` / `report.md`，不讀完整 transcript。
- 最後整合結果、檢查驗收條件，對使用者回報。

### Manager agent

- 輸入：top 的任務片段、相關 repo 路徑與限制。
- 負責一個功能、研究主題或開發流程。
- 產出：`spec.md`（範圍、介面、檔案、測試命令、驗收條件）、`tasks.json`。
- 啟動 engineering team nodes。
- 只讀 implementer 的 `handoff.md` 與 reviewer 的 `review.md`。
- 整理成 manager 的 `report.md` 往上回報。

### Implementer agent

- 輸入：spec、任務、自己的 worktree 路徑。
- 在獨立 git worktree 中實作、跑測試。
- 產出 `handoff.md`：修改檔案、假設、測試結果、風險、待處理問題。
- 產出 `diff.patch` 與可選的 commit（不要推送到遠端）。

### Reviewer agent

- 輸入：同一份 spec、implementer 的 diff / handoff、測試命令與輸出。
- 不直接修改實作用 worktree；它是一個獨立 session。
- 產出 `review.md`，包含明確 verdict、問題清單與必須修改的事項。
- 未通過就由 manager 讓 implementer 修正；設定最大重試次數，超過就升級回 top。

### 回報規則

- 子節點只往上一層報告，不讓同層節點直接互相對話。
- 完整對話與工具輸出留在各自 session；往上只傳結構化摘要與檔案路徑。
- 任何一層都不得把整份 transcript 複製進 prompt；只傳必要路徑與摘要。
- 審核結果與測試退出碼由編排器硬性檢查，不單靠模型口頭聲稱「完成了」。

## 5. 產物與目錄配置

避免把工作產物放進 repo 根目錄，否則會出現在模型 context、git status 或使用者的工作樹裡。建議放在
Freehand 私有目錄，每次執行一個 `run-id`：

```text
~/.freehand/swarm/<run-id>/
  brief.md
  plan.json
  plan.md
  state.json
  top/
    report.md
  managers/
    <manager-id>/
      spec.md
      tasks.json
      report.md
      teams/
        <task-id>/
          handoff.md
          review.md
          tests.log
          diff.patch
```

- `state.json` 記錄每個節點的狀態、session id、PID、狀態檔、token、成本、開始與結束時間，以及
  重試次數，方便中斷後續跑與預算控制。
- 實作使用的工作樹放在 `~/.freehand/worktrees/<run-id>/<task-id>/` 或 repo 外部的暫存位置；不要讓
  多個 implementer 共用同一份 working tree。
- `diff.patch` 由 worktree 的 git diff 產生；只有通過審核的變更才由 manager / top 合併回主工作樹。
- 所有產物都放在 `$FREEHAND_HOME`（預設權限 0700）底下，降低其他本機帳號讀取內容的機會。

## 6. 編排協定

### 6.1 流程

1. 使用者觸發 `/swarm <task>`，top agent 建立 `brief.md`。
2. Top 要求 manager 產出 `plan.json` / `spec.md`，再由編排器或 top 啟動 managers。
3. Manager 解析 spec，建立 `tasks.json`，每個 task 啟動一組 implementer + reviewer。
4. Implementer 在 worktree 實作並寫 `handoff.md`。
5. Reviewer 讀 spec + diff + 測試結果，寫 `review.md`。
6. 若 review 要求修改且未達重試上限，回到 implementer；通過後由 manager 彙整 `report.md`。
7. Top 讀取所有 manager 報告，執行最終驗收或整合，回報使用者。

### 6.2 結構化檔案格式

不需要依賴特定 YAML/JSON 套件；建議使用小型 JSON 檔，並由編排器驗證 schema。

Top 的 `plan.json` 範例：

```json
{
  "summary": "實作某功能",
  "acceptance": ["測試全數通過", "不影響既有 API"],
  "managers": [
    {"id": "research", "objective": "確認現有架構與介面", "scope": ["src/..."]},
    {"id": "implementation", "objective": "實作功能與測試", "scope": ["src/...", "tests/..."]}
  ]
}
```

Manager 的 `tasks.json` 範例：

```json
{
  "spec": "spec.md",
  "tasks": [
    {"id": "task-1", "objective": "完成解析器", "files": ["src/parser.py"],
     "acceptance": ["新增單元測試通過"], "test_commands": ["pytest -q tests/test_parser.py"]}
  ]
}
```

Reviewer 的 `review.md` 建議包含可由腳本解析的區塊，或另存 `review.json`：

```json
{"verdict": "approve", "issues": [], "required_changes": []}
```

編排器只接受「檔案存在、JSON 可解析、schema 正確、測試命令退出碼為 0、reviewer verdict 為
approve」的節點結果；模型在 stdout 的自由文字只當補充資訊，不當作完成證明。

## 7. Context、成本與流程控制

### 7.1 Context 控制

- 每個節點用全新的 session，不共用 transcript。
- 傳給節點的 prompt 只包含：角色、任務目標、驗收條件、必要檔案路徑與上一層摘要。
- 不把上一層完整 transcript 或全部工具輸出貼進下一層。
- 經過 manager 的摘要會流失細節，因此 `spec.md` / `handoff.md` 必須明確記錄介面、檔案、已知限制與
  驗收命令。
- 節點內需要讀大量程式碼時，讓該節點自己用 `bash` 讀取，不要由編排器預先塞入 context。

### 7.2 預算與並發

- 限制最大同時執行的節點數（例如 2–4），避免 provider rate limit 與成本暴增。
- 每個節點設 timeout；失敗或超時要把該節點標成失敗，不能卡住整個 swarm。
- 從每個 `--json` 結果累加 token 與 `cost_usd`；超過 run 預算就停止啟動新節點並保留目前狀態。
- 限制 implementer / reviewer 的重試輪數，避免無限來回。
- 收到 SIGINT 時終止整個子 process group，並在 `state.json` 留下中斷狀態。
- 可讓不同角色使用不同 model / effort：top 與 manager 較高，implementer 與 reviewer 依任務調整；
  具體設定由 skill/命令參數決定，不寫死在 Freehand 核心。

### 7.3 隔離與合併

- 建議要求工作目錄是 git repo；每個 task 用獨立 worktree 與 branch，避免多人同時修改同一工作樹。
- Implementer 只在自己的 worktree 修改與測試；reviewer 只讀 diff 與檔案。
- Manager / top 負責合併通過審核的變更；遇到衝突時回報，不自動 force push 或覆蓋使用者變更。
- 若專案不是 git repo，第一版可明確拒絕執行，避免用不安全的方式複製工作目錄。

## 8. 啟動方式比較

### A. 目前 session 作為 top agent（`/swarm <task>`）

- 使用者最直覺：在目前的 Web/終端對話中輸入 `/swarm ...`。
- 目前 session 的模型讀取 skill 後呼叫編排腳本，啟動 manager / engineering team。
- Top context 只收到精簡摘要，不會裝入所有子節點內容。
- 使用者可以在同一個對話中看到 top 的進度並即時補充指示。
- 缺點是 top agent 本身仍是一個普通 session，編排是否遵守流程要靠 skill 與腳本檢查。

### B. 獨立 wrapper（`freehand-swarm "<task>"`）

- 由腳本建立一個全新的 headless top session，再由它啟動 managers。
- 優點是完全隔離、可背景執行、容易套用統一預算與狀態。
- 缺點是多一層安裝與維護；使用者在 Web UI 看不到主要 top 對話，除非另外做狀態顯示。

建議先做 A（配合全域 skill 與 `/swarm` 指令），需要長時間背景執行或批次任務時再包一層 B。

## 9. 利弊分析

### 優點

- 真正把 context 分層，降低單一節點 context window 壓力。
- 並行處理不同 manager / task，可縮短總時間。
- 研究、實作、審核角色分離，透過 spec 與 review 檔案留下可追蹤紀錄。
- 不修改 Freehand 核心，不改變模型看到的 prompt / tool specs，也不影響 benchmark 行為。
- 每個節點都是普通 Freehand session，可用 `freehand sessions --all`、`freehand trace <id>` 單獨檢視。
- 可以從 `--json` 事件取得每個節點的用量與成本，做預算控制與事後分析。

### 成本與風險

- 編排複雜度：process lifecycle、timeout、取消、重試、worktree 合併衝突、狀態保存都要自行處理。
- 總 token 與成本可能高於單一 agent，尤其是規格不清、manager 過度拆解或 review 來回太多次時。
- handoff 摘要可能遺失重要細節，造成「傳話遊戲」；需要嚴格格式與必要時回讀原始檔案。
- 所有子 agent 都繼承使用者的權限與環境，沒有 sandbox；惡意或錯誤指令仍可能影響專案。
- Freehand 原生 UI 沒有 swarm 樹狀圖；第一版只能靠腳本輸出狀態與 session 列表追蹤。
- 很依賴模型的服從性；必須有腳本層硬性檢查（檔案、schema、測試退出碼、review verdict），不能只靠
  模型自述。
- 需要處理 provider 並發限制、認證共用、`$FREEHAND_HOME` 共用設定與 session 鎖等細節。

### 為什麼不做成核心內建

- 直接違反 `AGENTS.md` / `CONTRIBUTING.md` 對 sub-agent tool 與模型決策權的限制。
- 必須改動模型看到的工具與提示，需要 benchmark 證據與維護者同意。
- 要同時維護 CLI、Web、Desktop、ACP 的 UI、事件流、取消、計費與權限，工程量遠高於外部編排。
- 固定階層本身也是一種「替模型決定流程」，和 Freehand 的設計哲學衝突。

## 10. 實作路線

### Phase 0：Skill 散佈（已完成基礎）

- 使用 Web Settings → Skills 的 zip 匯入功能，把 swarm skill 與腳本安裝到
  `~/.freehand/skills/swarm-engineering/`。
- 用 `disable-model-invocation: true` 可讓 swarm 只在明確 `/swarm` 或指定的時候啟動。

### Phase 1：最小可跑原型

- `SKILL.md` + `scripts/swarm.py` + 模板。
- 只支援 Top → 1 Manager → Implementer + Reviewer，序列執行。
- 不使用平行，不自動合併；每個 commit 前人工檢查。
- 驗證：小任務實作、審核退回、重試上限、成本統計、取消流程。

### Phase 2：可靠性與並行

- 多 manager / 多 task 並行與最大並發數限制。
- worktree 建立、分支、diff 收集、合併與衝突升級。
- 預算上限、timeout、process group 取消、中斷後從 `state.json` 續跑。
- 用假的 `freehand` 執行檔或 fake provider 測試編排器流程，不呼叫真實模型 API。

### Phase 3：使用體驗

- 可選的 `freehand-swarm` wrapper。
- 狀態摘要輸出（目前節點、成本、失敗原因）。
- 若之後真的需要，再討論是否在 Web/Desktop 加一個只顯示狀態的 swarm 頁面；仍不新增模型工具。

## 11. 安全注意事項

- Freehand 沒有 sandbox；所有子 agent 都以使用者權限執行指令與讀寫檔案。
- 子 agent 繼承環境變數與憑證；不應把敏感憑證寫進 prompt、handoff、report 或 `state.json`。
- Session transcript、journal、trace 會保存模型看過的所有內容，包括指令輸出；若處理敏感資料要先用
  `freehand gc` 或既有政策清理。
- 匯入的 skill zip 與其中的腳本都是使用者信任的輸入；模型仍可能因專案內容或網路內容而偏離指示。
- 建議預設只讓頂層或 manager 執行合併與推送，且預設不推送；推送前保留人工確認。

## 12. 待決問題

- `/swarm` 的 top agent 應該是目前 session，還是獨立 wrapper 啟動的新 session？
- `spec.md` / `handoff.md` 是否要固定為可由腳本檢查的 JSON + Markdown 雙格式？
- 預設並發數、單節點 timeout、成本上限與重試上限要多少？
- 是否要求專案必須是 git repo（worktree）才能跑 swarm？
- 失敗的 run 要保留多久，是否需要自動清理 worktree 與產物？
- 哪些模型適合哪一層角色，如何避免不同 provider 之間的介面差異？
