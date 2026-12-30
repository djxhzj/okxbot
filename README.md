# OKX 机器人（云端版）

密钥走 GitHub Secrets，不在代码里，也不进仓库。

- `bot_once.py`：一轮完整执行（拉 1H K 线 → MA20/50 交叉 → 开平仓 → 写 state）
- `config.json`：参数（币种、杠杆、止损止盈、移动止损、持仓上限）
- `.github/workflows/bot.yml`：每 15 分钟跑一次，并把状态提交回 `docs/state.json`
- `docs/`：控制台页面（GitHub Pages）

安全：机器人只管理自己开的单（`own` 列表），账户里其它手工仓位一律不碰。
