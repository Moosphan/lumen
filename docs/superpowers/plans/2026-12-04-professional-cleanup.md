# 既白专业清理实施计划

## 交付顺序

| 工单 | 代码入口 | 验收 |
| --- | --- | --- |
| #54 首页清理计划 | `Sources/Lumen/CleanupPlan.swift` 汇总扫描条目，`Ranking.swift` 在盘点投影阶段构建，`Overview.swift` 显示，`LumenApp.swift` 将分组及盘点版本传入现有审阅页 | 原因分组、保留项排除、共享身份去重、没有重新盘点、进入精确范围 |
| #53 回收口径 | 同一个占用估算用于首页和 `Review.swift` 操作预演。通过 `service.measure_batch` 和 `Results.swift` 显示卷空间的实际变化 | 隔离和废纸篓即时回收为 0，无法核算的操作不显示估算保证，保留旧记录兼容 |
| #56 增长和预算 | 扩展 `engine/lumen/service.py` 的增量快照，原生工作台复用已有扫描 | 比较相同范围内的历史快照，历史有界，预算提示不触发清理 |
| #55 任务草案 | 复用 `engine/lumen/task_closeout.py` 引用证据和 `Workspace.swift` 审阅入口 | 草案只读，保留不明引用、活跃修改和交付物 |
| #52、#59 生产规则和应用归属 | `app_cleanup.py`、`developer_caches.py`、`macmanage.py` | 按工具版本及真实环境逐条验收，未知版本和共享容器保持保守 |
| #58、#60、#61 卷、媒体和模型 | 分别扩展 `disk_usage.py`、`SpaceBrowser.swift`、`model_recovery.py` | 只读盘点先于处置，覆盖断开、未识别引用、冲突及恢复校验 |
| #57 正式发布 | `scripts/package.py` | 用有效 Developer ID 和公证配置生成并验收正式包 |

## 首批实施

- [ ] 给 `tests/native/StoreSmoke.swift` 增加分组、保留、硬链接和稀疏文件夹具，运行 `./tests/native/smoke.sh` 观察失败。
- [ ] 实现 `CleanupPlan(entries:)`，把计划加到扫描投影，并在首页按分配量展示。选择分组时复用现有文件审阅、计划和执行前复核。
- [ ] 在 `BatchPreview` 显示逻辑大小、已分配空间、即时和条件回收；沿用引擎记录的实测变化。
- [ ] 运行 `./scripts/test-isolated.sh`、`./tests/native/smoke.sh`，再在 GitHub 托管 macOS 用演练数据验证首页下钻。生成本地运行包并校验签名和 ZIP。验证不扫描用户磁盘、安装应用或调整权限。
