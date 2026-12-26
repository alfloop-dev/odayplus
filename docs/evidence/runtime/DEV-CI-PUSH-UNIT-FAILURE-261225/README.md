# dev 推送 CI 產品單元測試失敗調查

- 任務：DEV-FIX-D9E2943AA660E2E8
- 原卡：ODP-DEV-RELEASE-SUPERSEDED-STARVATION-20261225
- 調查基準：`124e5caa79e542475021eecfbe4d3975c11ffdd1`
- 讀取時間：2026-12-25 18:57Z 至 19:10Z

## 結論

1. **失敗的是部署腳本的測試，判定為測試競態，不是產品缺陷。** 測試用的假 gcloud 存檔時會先清空檔案再寫入。另一個行程剛好在這時讀檔，就會讀到空內容。
2. **這不是第一次。** 同一案例、同一斷言在 2026-12-24 的 dev 推送 CI 也失敗過。四個在途 PR 都沒有涵蓋。
3. **會再發生。** 合併群組跑同一個分片，所以它可能擋下合併；發生在 dev 推送 CI 時，該提交不會請求自動發布。
4. **自動發布不看前一筆提交的失敗。** 124e5caa 的 CI 略過產品測試後仍請求了發布。那次發布沒有部署，但原因是 dev 又有新合併，不是前一筆失敗。
5. **最小修正是一處測試程式**，尚未修改，需 Supervisor 擴充範圍。見「最小修正」。

## 失敗案例

| 項目 | 值 |
|---|---|
| CI run | 51815566103，attempt 1，`push`，`a7ea4fcaa759db9b8dcd74f3dcbd2909ba667cb8` |
| job | 160197166852，`product-lint-unit (0)` |
| 步驟 | `Test product code`，17:43:39Z 至 18:07:59Z |
| 結果 | 1 failed、5399 passed，1450.53 秒 |
| 單一案例耗時 | 未知，CI 沒有輸出 |

唯一失敗的案例：

```text
tests/ops/test_cloud_run_live_deployment.py::test_triggers_stay_paused_until_the_migration_is_known_to_have_ended[closing-step-running]
tests/ops/test_cloud_run_live_deployment.py:11907: AssertionError
E  assert "trigger 'scheduler-trigger' is held PAUSED and needs manual recovery" in "This step restores
   Cloud Scheduler triggers only; check API/Web traffic separately.\nError: migration Job 'oday-migra...rigger'
   need manual recovery; do not start another release first (it would record the paused state as the original).\n"
```

中間的 `...` 是 pytest 省略的，CI 紀錄裡沒有完整 stderr。

同一 run 的 `orchestrator-shard (rest)`（job 160191424431）停在 `actions/checkout`：16:57:42Z 開始，17:12:41Z 被取消，共 899 秒。該 job 上限是 15 分鐘。這與 PR #2150 記錄的取碼停滯（897 至 898 秒）相同，此處不再調查。

## 與合併群組比對

| | 合併群組 | dev 推送 |
|---|---|---|
| CI run | 51808032643 | 51815566103 |
| job | 160167484035 | 160197166852 |
| SHA | a7ea4fca | a7ea4fca |
| 分片 0 | 5400 passed，1209.21 秒 | 1 failed、5399 passed，1450.53 秒 |
| 執行機映像 | 20261214.36.1 | 20261214.36.1 |

程式、案例數與執行機映像都相同，只有結果和耗時不同。dev 推送那次慢約 20%。

## 先前的同一失敗

| 項目 | 值 |
|---|---|
| CI run | 51538792787，`push`，`31c689082b46e0c7672c12d6680fb8fc0ae9ccbd` |
| job | 159283030026，2026-12-24 08:19:22Z 結束 |
| 結果 | 1 failed、5353 passed，斷言文字與這次完全相同 |
| 同 SHA 的合併群組 | run 51534248228，成功 |

掃描範圍是 2026-12-24 01:00Z 之後建立的 260 個 CI run。`product-lint-unit (0)` 有 152 次跑到成功或失敗，其中 5 次失敗，2 次是這個案例，都在 dev 推送。早期部分 run 可能還沒有這個測試，所以 2/152 只是粗略比例。

## 原因：測試競態

1. 測試用 SIGKILL 只終止發布腳本。腳本啟動的假 gcloud（`run jobs execute`）仍在執行，睡 0.5 秒後才存檔。
2. 測試同時執行收尾步驟，它也透過假 gcloud 讀同一個 `cloud.json`。
3. 假 gcloud 用 `path.write_text(...)` 存檔（`tests/ops/test_bluegreen_release.py:559`），會先清空再寫入。
4. 收尾步驟若在清空後、寫入前讀檔，JSON 解析失敗。`pause_scheduler_trigger` 因此失敗，腳本改印 `could not be confirmed PAUSED`（`product_ops/deployment/cloud_run_release_traffic.sh:1004`），測試等待的那一行就不會出現。

本機未改動的測試中，呼叫紀錄顯示 `closing-step-running` 的殘留行程，正好在收尾步驟列出執行紀錄之後、讀取排程器之前存檔。

腳本讀不到排程器狀態時回報「無法確認」並以失敗結束，是正確的保守行為，所以不是產品缺陷。

**依據的限度：** CI 紀錄省略了中段 stderr，沒有直接看到 JSON 解析錯誤。判定依據是程式路徑，加上本機重現出與 CI 逐字相同的斷言輸出。

## 本機重現

環境：4 核主機、Python 3.12.14、假 gcloud 與虛構資料，沒有連線任何部署環境。放大競態的外掛只放在任務暫存目錄，沒有修改 repo。

```bash
F=tests/ops/test_cloud_run_live_deployment.py::test_triggers_stay_paused_until_the_migration_is_known_to_have_ended
python -m pytest -p no:cacheprovider -q "$F[closing-step-running]"
```

| 條件 | `closing-step-running` | `closing-step-unreadable` | 兩個 `handler` 案例 |
|---|---|---|---|
| 未改動 | 5 次全過 | 2 次全過 | 各 1 次，通過 |
| 清空後停 1 秒再寫入 | 1 次，失敗（較早的斷言） | 1 次，失敗 | 各 1 次，通過 |
| 同上，並固定在列出執行紀錄後才清空 | 3 次全失敗，輸出與 CI 相同 | 1 次，失敗 | 未跑 |
| 寫暫存檔、停 1 秒、再 `os.replace` | 1 次，通過 | 1 次，通過 | 各 1 次，通過 |
| 同上，並固定在列出執行紀錄後才存檔 | 2 次全過 | 1 次，通過 | 未跑 |

**未改動的測試沒有在本機自然重現。** 只有放大空窗後才會失敗。

放大空窗後的完整 stderr（路徑與追蹤中段省略）：

```text
Error: migration Job 'oday-migration-r-aaaaaaaaaaaa' is still running: oday-migration-r-aaaaaaaaaaaa-running0.
  File ".../fake_gcloud.py", line 6, in <module>
    data = json.loads(path.read_text())
json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)
Error: trigger 'scheduler-trigger' could not be confirmed PAUSED; check it now.
```

另外單獨測讀寫：一個行程反覆存同一份 5004 位元組的 `cloud.json`，另一個反覆讀，各 8 秒。這是刻意密集的壓力，不代表 CI 的發生率。

| 存檔方式 | 讀取次數 | 讀到不完整內容 |
|---|---|---|
| `write_text`（現況） | 32054 | 7816 |
| `os.replace` | 33341 | 0 |

## 在途 PR 對照

四個 PR 的差異都沒有碰到失敗的測試檔、假 gcloud 或 `cloud_run_release_traffic.sh`。

| PR | head | 修改內容 | 涵蓋此失敗 |
|---|---|---|---|
| #2130 | `5f4778fa58` | 任務中心前端測試 | 否 |
| #2135 | `58d0f4eb05` | 治理頁與登入啟動的前端測試 | 否 |
| #2145 | `8b52705905` | 人工補件執行程式與其測試 | 否 |
| #2151 | `2082a2ff51` | 物件雷達版面的瀏覽器測試 | 否 |

也搜尋過 PR 與 `docs/`，沒有找到相同的調查或修復。

## 最小修正

需要 Supervisor 擴充範圍的檔案：

- `tests/ops/test_bluegreen_release.py`
- `tests/ops/test_cloud_run_live_deployment.py`（回歸測試）

`tests/ops/test_bluegreen_release.py:559` 的 `save()` 改成先寫暫存檔再取代：

```python
    temp = path.with_name(f"{path.name}.{os.getpid()}")
    temp.write_text(json.dumps(data))
    os.replace(temp, path)
```

回歸測試：先開啟 `cloud.json`，執行一次假 gcloud 的 `scheduler jobs pause`，再從已開啟的檔案讀取。讀到的必須仍是完整的舊內容，且重新開檔要看到 `PAUSED`。這個寫法不靠時間差。在暫存目錄試過：現況不符合，修正後符合。

- **尚未驗證：** 修正後只跑過上表的 4 個案例。這個假 gcloud 由多個測試共用，修正卡應跑完上述兩個測試檔。
- **不建議的作法：** 延長等待或重跑，都不能消除讀到空檔的可能。
- **修正不處理的情況：** 殘留行程存的是它啟動時讀到的舊資料，理論上可能蓋掉較新的狀態。這次失敗與此無關，也沒有觀察到實例。

## 自動發布如何看待前一筆失敗

124e5caa 的 dev 推送 CI 是 run 51822387169，結論為成功，產品測試全部略過。

| 順序 | 行為 | 位置 |
|---|---|---|
| 1 | 推送時只比較推送前後兩個 SHA。a7ea4fca 到 124e5caa 只改一份文件，判為 `development_tooling` | `.github/workflows/ci.yml:155-171` |
| 2 | 此範圍略過 `product-lint-unit` 等產品工作 | `.github/workflows/ci.yml:629` |
| 3 | 彙總工作 `product` 在此範圍接受略過，回報成功 | `delivery_toolchain/governance/verify_ci_product_jobs.py:82` |
| 4 | 發布請求只要求本次 run 的 `orchestrator` 與 `product` 成功，效能與 E2E 可略過 | `.github/workflows/ci.yml:2467-2474` |
| 5 | 發布端只核對該候選 SHA 自己的 CI 結論，以及它是否仍是 dev 最新提交 | `delivery_toolchain/release/automatic_dev.py:133-147` |

**這條流程沒有任何一步會讀前一筆提交的 CI 結果。** 124e5caa 包含 a7ea4fca 的全部內容，因此 a7ea4fca 在 dev 推送的產品測試失敗不會擋下它。

實際經過：

| 時間 | 事件 |
|---|---|
| 18:46:32Z | a7ea4fca 的 `product` 失敗，發布請求工作被略過 |
| 18:55:31Z | 124e5caa 請求發布，建立 run 51832543190 |
| 19:00:54Z | PR #2148 合併，dev 前進到 `1af5ba6147` |
| 19:01:01Z | run 51832543190 在 preflight 停止：`Candidate was superseded; the newer dev CI owns the next release.` |

該 run 的建置與部署工作都被略過，沒有部署任何內容。若 dev 當時沒有前進，這項檢查不會因前一筆失敗而拒絕。

這次放行的程式有測試依據：a7ea4fca 在合併群組以同一 SHA 通過了全部產品測試。流程本身並不檢查這一點。

PR #2155 正在修改 `automatic_dev.py` 的「已被取代」判斷。本卡只記錄現況，沒有評估或修改該 PR。

## 範圍與接回

- 本卡只新增這份文件。沒有修改產品程式、測試或 `ci.yml`，沒有重跑或取消 CI，沒有手動入列或部署。
- 合併後，在 ODP-DEV-RELEASE-SUPERSEDED-STARVATION-20261225 記錄 PR、核准 head、合併 SHA 與判定結果。原卡的候選、獨審與部署收據要求不變。
- 待 Supervisor 決定：是否為「最小修正」開卡並擴充上述兩個測試檔的範圍。
