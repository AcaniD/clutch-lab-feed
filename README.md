# Clutch Lab L1 云端零成本快照源（方案 A：GitHub Actions + GitHub Pages）

本目录是完全独立的零成本云端快照生成器，**不修改桌面 HTML 与 Windows 包**，用于为 iOS 端 Clutch Lab 提供 `< 300ms` 秒级拉取的 `feed-lite.json`、`vrs.json` 与不可变赛前账本 `ledger.json`。

## 3 分钟上线步骤（0 元 · 免绑卡）

1. 在 GitHub 新建一个 **Public** 仓库（例如 `clutch-lab-feed`），将以下文件放入仓库：
   - `sync_cloud.py`
   - `team-aliases.json`
   - `.github/workflows/sync-feed.yml`（直接复制本目录下的 `github-workflow-sync.yml`）
2. 进入仓库 **Settings → Secrets and variables → Actions → New repository secret**：
   - Name：`PANDASCORE_TOKEN`
   - Secret：粘贴你在 [PandaScore Dashboard](https://dashboard.pandascore.co/) 复制的 Free Access Token。
3. 进入仓库 **Settings → Pages**：
   - Source 选择 **GitHub Actions**。
   - 切到 **Actions** 标签页，点一次 **Run workflow** 触发首次同步。
4. 完成后把你的站点地址（例如 `https://<你的用户名>.github.io/clutch-lab-feed`）填入 iOS App「**数据 → 数据源设置**」即可开启 L1 秒级同步！
