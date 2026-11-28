# 评测固定图片素材来源、商品一致性与使用权限记录

本目录存放 `tests/eval_dataset.json` 中图片检索评测用例的固定输入素材，通过 SHA-256 锁定文件内容，确保跨版本评测输入一致。

| 文件名 | 对应评测用例 | 图片实际商品信息 | 用例简报（`brief`）一致性 | 来源说明 | 使用权限与合规边界 | SHA-256 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `sample_beverage.jpg` | `cn_img_beverage`（CN / `zh`） | 元气森林白桃味苏打气泡水（480mL 透明 PET 瓶装，标贴印有“0糖｜0脂｜0卡”） | `30秒TVC，年轻白领，零糖白桃苏打气泡水，清爽解腻`（与瓶身品类、口味及零糖卖点完全一致） | 复用项目 Phase 2A 已完成在线闭环验证的商品测试图（`runs/20261125-175551/product.jpg`） | **仅限项目内部研发与离线/在线评测输入使用**；画面含第三方品牌商标与包装装潢，不得用于公开数据集发布、对外展示或商业推广 | `ee2f42924c81e0531dcb7beb4fbae11fc77e7e035a8a1bd5efc443218bc6ad23` |
| `sample_skincare.jpg` | `us_img_skincare`（US / `en`） | Skeyndor Natural Defence CC Cream Age Defence SPF30（管装抗老防晒修颜面霜，色号 01，英文/西文包装） | `Anti-aging SPF30 skincare and colour-correcting face cream commercial`（与管身印刷的 `CC CREAM / AGE DEFENCE SPF30 / COLOUR CORRECTING CREAM` 完全一致） | Wikimedia Commons: `https://commons.wikimedia.org/wiki/File:CC_cream.jpg`（原图 `https://upload.wikimedia.org/wikipedia/commons/2/23/CC_cream.jpg`） | **摄影版权为 CC0 1.0 Universal Public Domain Dedication**（`https://creativecommons.org/publicdomain/zero/1.0/deed.en`，无署名要求）；因包装含第三方注册商标，同样限定仅作评测输入素材使用 | `9564f78597f3291de21d9899b50994352a0ce74162634f9b6d025a777cb7c104` |
