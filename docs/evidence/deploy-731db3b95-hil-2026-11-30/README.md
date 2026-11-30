# #1582 + #1583 + #1584 整合部署 — Z2 HIL（2026-11-30）

- 部署來源：main `731db3b95c19a2875f3e0e6d71ff635196def1d4`
- Z2 Runtime：`0.2.1-7b473ff370b5` → `0.2.1-731db3b95c19`
- 與線上版本的 runtime 差異 = #1583（`ce98c173f`）、#1582（`266ed0c79`）、#1584（`731db3b95`）。
  #1581（`97d6a7e89`）的 runtime 路徑與 `7b473ff3` 相同，原本就已在線上。
- Kit：Z2 PS release push run 46363830932，`plasma-z2-ps-kit-0.2.1-731db3b95c19.tar.gz`，sha256
  `f2d667608714b04d0f3fc749ca1fd2ce7e65b111c47fe178e2b0eaaeec8f473f`（與 sidecar 一致）
- Kit 內 OpenOCD artifact：`plasma-openocd-0.12.0-9ea7f3d647c8-e4cc0a7af3680a7d-linux-armv7l.tar.gz`，sha256
  `35f9cae0263e835860d0ba0bf3765e8b37f0fa04d652105a714394565d5316bb` = `release/openocd-artifacts.json` 的 armv7l pin
- Rollback：Runtime `0.2.1-7b473ff370b5`

## 結果

| 項目 | 結果 |
|---|---|
| D1 經 Manager 的 HTTP Runtime 部署 | **PASS** |
| D2 #1582 部署後重啟 `plasma-bootstrap` | **PASS** |
| D3 #1584 新 engine 與舊目錄並存 | **PASS** |
| H1 Site 2 E/P/V | **PASS** |
| H2 Sites 1+2 同時 E/P/V ×5（同一顆 IC） | **PASS** 10/10 |
| #1583 preinstall-recovery | **NOT_EXERCISED**：部署沒有失敗 |

## 事前檢查

- **Z2**：
  - Runtime `0.2.1-7b473ff370b5`。
  - Deployment API 為 `succeeded`（沒有遺留的 `recovery_required`）。
  - Active Set Gen33 `bfc22721`。
  - `programming-engines/openocd/` 下只有舊的 `0.12.0-9ea7f3d647c8`（10/15 build）和各 plasma_swd engine。
- **SWPC**：`plasmactl diagnose --all` 顯示 z2 ready，`active_job_count` 0，Site 1/2 都 idle，Reservation `NONE`。

## D1 HTTP 部署 — PASS

- **執行**：經 Manager（`/api/registry/z2/bootstrap`）以 1 MiB chunk 上傳 113 次並 commit，**只送一次**部署 POST，
  之後持續唯讀 GET 輪詢。
- **Transaction**：`91d636caaf5f4bfd8e4db0841c9ba93e`，upload `599e5b4a9d10461e86450c38b268d196`。
- **時序**：上傳花 52.1 秒；在 147.1 秒時進入 `succeeded`。
- **過程**：
  - 輪詢在 103.5 秒時，Runtime 已經換成 `0.2.1-731db3b95c19`。
  - 145.1 秒時有一次 GET 回 HTTP 409，發生在 `plasma-bootstrap` 重啟期間。下一次輪詢（147.1 秒）就恢復正常，
    沒有超出 bounded retry 範圍。
- **與前次的差別**：#1582 evidence 記錄的 `openocd-runtime: existing OpenOCD runtime content does not match`
  失敗這次沒有出現。kit 帶的是 content-addressed 的新 engine id，安裝成新目錄，不再跟舊的
  `0.12.0-9ea7f3d647c8` 比較內容。

## D2 Bootstrap 重啟（#1582）— PASS

`/var/lib/plasma-bootstrap/bootstrap-restart-receipt.json`：

- `state=restarted`，`mode=http`，`release_id=0.2.1-731db3b95c19`
- 新 PID 1696，unit 為 `plasma-bootstrap-restart-6d6b3714cd4a4a6a9dbf351a82483365`
- `bootstrap-running-code.json` 的 resident 檔案 sha 與 receipt 一致

Manager 部署後的狀態：`runtime=0.2.1-731db3b95c19`，`deployment=succeeded`，`bootstrap_restart=restarted`。

## D3 OpenOCD engine（#1584）— PASS

- **安裝**：新目錄 `/opt/plasma/programming-engines/openocd/0.12.0-9ea7f3d647c8-e4cc0a7af3680a7d`，
  包含 `bin/`、`share/`、`plasma-runtime.json`。舊的 `0.12.0-9ea7f3d647c8` 沒有被改動。
- **`bin/openocd --version`**：`Open On-Chip Debugger 0.12.0-g9ea7f3d (2023-01-14-20:14)`。
  build 時間是固定的，也沒有 `-dirty`。
- **binary sha256**：`d01e4893fe7d48e978b1eaaf5af4ae437a75fb153a42edc935cc7d94ea6f636a`

## H1 / H2 — PASS

都用 `plasmactl program submit --icpn STM32F103C8T6 --operations erase,program,verify --retry-limit 0`，
image 為 `plasma-blue-pill-cdc-v0.2.bin`（sha256 `e691ab23…`）。

| | Batch | 時間（UTC） | Jobs | 結果 |
|---|---|---|---|---|
| H1 `--target z2:2` | `ee0d6b326a2d88ce50f1ccdf38fe20d6` | 06:29:47–06:29:58（11.2 s） | `job-20261130-062948-58a916ec` | PASS，safe_off |
| H2 `--target z2:1,2 --repeat 5 --replace-ic no` | `e78745ca375144d1dce33b9cc3b66166` | 06:30:03–06:30:53（49.7 s） | 10 個 attempts（最後兩個：S1 `job-20261130-063044-3e73d36d`、S2 `job-20261130-063042-c1528c5f`） | PASS 10/10，safe_off |

H2 每個 Cycle 約 10 秒，跟 H1 的單 Site 時間相當，代表兩個 Site 是同時在燒錄。

事後檢查：z2 ready，`active_job_count` 0，Site 1/2 idle，Deployment API `succeeded`。

## 範圍限制

- **Site Job 沒有用到 #1584 的 binary。** Site Worker 用的 engine 由 `/etc/plasma/site-worker-engine.json` 選定：
  `openocd_root=…/0.12.0-5088db4c9154-plasma-swd-b8a7db670649-fdfb24a3f543`，`plasma_swd` ABI 5，2000 kHz，
  這次部署沒有改變它。所以 H1/H2 證明的是「部署後燒錄沒有退化」，不是「#1584 的 binary 能燒錄晶片」。
  #1584 這次驗證到的是兩件事：
  - kit artifact 與 pin 一致。
  - HTTP 部署不再因為 OpenOCD 內容不一致而失敗。
- 沒有變動：Root、FPGA、Active Set、SWPC Control Station。
- 沒有測試 #1583 的恢復路徑，因為部署沒有失敗。
