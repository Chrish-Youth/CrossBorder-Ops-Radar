# CrossBorder Ops Radar

上传跨境电商每日运营数据，按 SKU、平台或国家/地区查看运营指标、定位异常，并下载 Excel 报表。数据校验、指标计算、诊断和导出都可以在本机完成，无需 API 密钥。

## 启动

已安装依赖的 Windows 用户可以直接双击 `start_demo.cmd`。首次使用时，在项目目录用 PowerShell 运行以下命令（已用 Python 3.11 验证）。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\start_demo.cmd
```

也可以用虚拟环境中的 Python 运行 `python -m streamlit run app.py`。关闭服务时在启动窗口按 Ctrl+C。

## 试一次退款排查

1. 上传 [正常经营样例](data/demo/interview_success.xlsx)，保留默认的 **SKU** 维度，点击 **运行分析**。
2. 在 **数据校验** 中确认 56 行全部有效。在 **诊断信号** 中找到 `DEMO-HIGH-REFUND-DE`，它的期间退款订单比为 **29%**，超过 **10%** 的演示阈值。先核对退款对应的原订单日期，再判断是否有当期售后问题。
3. 需要导出时，点击 **生成 Excel 报表**，完成后点击 **下载 Excel 报表**。工作簿包含汇总（`Summary`）、校验问题（`Validation Issues`）、指标（`Metrics`）和诊断（`Diagnostics`）四张表。生成失败时可直接重试。

| 还可以尝试 | 按 SKU 分析时会看到 |
| --- | --- |
| [数据质量问题](data/demo/interview_quality_issues.xlsx) | 4 行有效，8 行排除。校验明细解释了排除原因，有效行继续参与计算。 |
| [缺少国家列](data/demo/interview_fatal_missing_country.xlsx) | 提示缺少必填列 `country`，停止计算指标，仍可下载校验报告。 |

## 使用自己的数据

支持 CSV 和 XLSX。每行代表同一天、同一平台、同一国家/地区、同一 SKU 的汇总。可参照 [CSV 样例](data/sample_ecommerce_data.csv) 的表头。

| 必填列 | 填写口径 |
| --- | --- |
| `date`, `marketplace`, `country`, `sku`, `product_name` | 日期格式为 YYYY-MM-DD。SKU 建议存为文本，以保留前导零。 |
| `impressions`, `clicks`, `orders`, `units_sold` | 曝光量、点击量、订单数、销售件数，使用非负整数。 |
| `sales`, `ad_spend` | 销售额和广告花费，单位为 USD。 |
| `refunds`, `inventory` | 退款订单数和当日结束时的库存，使用非负整数。跨日分析取各商品在对应平台、国家/地区的最新库存。 |

| 可选列 | 填写口径 |
| --- | --- |
| `currency` | 省略时按 USD 处理，页面和报表会提示。提供后每行都须为 USD，忽略首尾空格和大小写。混币、非美元或空白都会阻止整份文件汇总。请先自行换算全部金额。 |
| `ad_sales` | 与广告花费口径一致的广告归因销售额（USD），填非负数。确实没有归因销售时填 0。缺失或无效时保留该行并提示，所属分组的归因销售额和广告 ROAS 留空。 |

系统自动修正已知列名的首尾空格和大小写。若同时存在 `sales` 和 ` Sales ` 等重名列，系统会停止计算。两到三位英文字母的国家或地区代码统一转为大写。

同一天、同一平台、同一国家或地区、同一 SKU 的记录只计一次。完全重复、仅格式不同（如 `200` 和 `200.00`）或仅导出批次（`export_batch`、`export_batch_id`）不同，保留首次记录。金额、库存或其他扩展列（如仓库）有差异时，同一业务键的冲突记录全部排除。请先核实来源再重新汇总。

有销售额却无订单或销量、有订单却无销量、花费大于零却无曝光和点击、同站点 SKU 对应多个商品名，均提示核查并保留记录。所有行都被排除时，状态为 `NO_VALID_ROWS`，只提供校验和 Excel 导出，不开放 AI 洞察。

## 如何解读指标

- **综合投产比（MER）** 用总销售额除以广告花费，沿用导出字段 `roas` 和诊断代码 `LOW_ROAS`。**广告 ROAS** 用 `ad_sales` 除以广告花费，导出为 `ad_roas`。归因数据完整时优先检查广告 ROAS（`LOW_AD_ROAS`），否则只检查 MER。金额采用十进制累加，比率按分组总量计算，分母为零时留空。
- **订单** 按 SKU 累加，一笔订单包含多个 SKU 时可能重复计数。CVR 为关联订单数除以点击量，可能含自然订单，可超过 100%。AOV 和 CPA 分别用销售额和广告花费除以关联订单数。若需去重后的整单客单价，请使用带订单号的明细另行核算。
- **期间退款订单比** 用期间退款订单数除以期间关联订单数。退款可能来自更早的订单，比值可超过 100%，无法据此确定本期售出订单的最终退款率。
- **库存** 按平台、国家或地区和 SKU 分别取最新有效快照，再汇总。`inventory_as_of` 显示快照日期，各站点日期不同时显示范围。若更新记录被排除，会提示沿用旧快照。某个站点有销量且最新有效库存为零，即使整体库存为正也会提示断货。按日分析只检查当日数据，快照日期即 `date`。站点、SKU 和快照日期见诊断表和 Excel 的 `evidence`。

## 可选的 AI 洞察

要让 DeepSeek 用中文解读结果，可先关闭应用，在 PowerShell 中设置本次会话的密钥，再从同一窗口启动。输入时密钥会隐藏。

```powershell
$env:DEEPSEEK_API_KEY = [System.Net.NetworkCredential]::new('', (Read-Host 'DeepSeek API key' -AsSecureString)).Password
.\start_demo.cmd
```

分析成功后，点击 **生成 AI 洞察** 才会向 DeepSeek 发送经营数据，可能产生 API 费用。每次点击最多发送一次请求，超时后可手动重试。DeepSeek 返回用量时，摘要下方会显示输入和输出 Token 数。重新生成失败会保留同一分析上次成功的结果，切换文件或分析维度会清空旧洞察。

如果明细超过 200 个分组、500 条诊断信号，或完整提示词超过 100,000 字节，系统会发送全量经营汇总和部分明细。优先选择触发诊断的分组，再按广告花费、销售额从高到低排列。每个入选分组都带上对应的全部诊断信号。页面会显示实际覆盖范围，Excel 报表仍包含全部分析结果。

## 运行测试

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
```

测试使用离线模拟响应，无需配置 DeepSeek 密钥。
