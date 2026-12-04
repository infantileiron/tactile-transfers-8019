# 点径站·触觉步行换乘导引

展馆交通口按无台阶与触觉标线要求推荐换乘路径，用核验回执校准到达率。

## 本地运行

运行环境为 Python 3.11.2。只使用标准库，SQLite 以 WAL 模式保存状态。

```sh
python3 -m app seed
python3 -m app demo
python3 -m app deltas --limit 4
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m unittest
```

正常样例首条结果为 `TG-COVER`。异常样例结果为空或需澄清。

## 业务流程

- 按入口出口和导引需求查找路线
- 记录已核验的抵达回执与失败回执
- 校准下一版路线得分
- 临停路线立即停止推荐

## 路线版本与核验回执

展馆调整路线时会沿用原编号（同一 `id` 的新版本）。回执按以下规则归并：

- 回执归档时绑定当时**已发布推荐版本**的排序投影（入口 `from`、出口 `to`、用时 `minutes`、导引条件 `guides`），并记录 `attributed_generation`。晚到的回执即使对应路线已临停（`available=false`）或已用 `withdrawn=true` 撤回，也照常接收并归档。
- 只有四项排序投影与当前已发布路线完全一致，回执才参与当前排序；仅修改名称（`title` 等）签名不变，回执照常计入。四项中任一变化后，旧版回执保留但不再计入新版排序；新版回执按新投影计数。
- 同一核验单号（同一 `receipt` 引用、同一账号）再次提交且仅 `arrived` 不同，视为**更正抵达状态**：以同一回执 `id` 产生新版本，校准仍只计一次试验并采用更正后的状态，原始版本归属不变。
- 相同 `Idempotency-Key` 的原单重试读回首次结果，不会重复计入，也不会冲掉之后的更正（审计事件同样只记一次）。
- 草稿（未发布的路线新版本）存在时 `verify-arrival` 仍照常收回执：回执保存在现行记录头表，下一次查询即用符合签名条件的回执排序；查询的候选路线与 `generation` 始终以当前已发布快照为准，草稿路线不会提前上线。`close-route` 等路线变更仍受“草稿与发布不一致需先显式发布”的版本冲突保护。

更正示例（先报未抵达，再更正为已抵达；更正须换用新的幂等键）：

```sh
python3 -m app --actor station-a --role viewer operate receipt-fail.json --key receipt-1
python3 -m app --actor station-a --role viewer operate receipt-ok.json   --key receipt-2
python3 -m app --actor station-a --role viewer operate receipt-fail.json --key receipt-1  # 读回原结果
```

## HTTP 服务

设置三个不同的 CATALOG_*_TOKEN 后运行 `python3 -m app serve --seed`。使用 Docker 时，也可运行 `docker compose up --build`。默认绑定同机的 8000 端口。

可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。
