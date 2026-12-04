import AppKit
import SwiftUI

struct StorageUsageDetail: View {
    @ObservedObject var store: Store
    let category: InventoryCategory
    @State private var byCategory = true
    @State private var collapsedGroups: Set<String> = []
    @State private var expandedTypes: Set<String> = []
    @State private var showingAPFS = false

    private var scanning: Bool { store.busy == "scan_disk_usage" }

    var body: some View {
        if category.id == "unclassified" {
            unclassified
        } else {
            categoryDetail
        }
    }

    private var unclassified: some View {
        let details = store.diskUsage?["unclassified_details"] as? Object
        return VStack(alignment: .leading, spacing: 18) {
            summary(details)
            if showingAPFS { APFSLayoutPanel(store: store) }
            if let details {
                if details.number("found_bytes") > 0 {
                    breakdown(details, grouped: true)
                } else {
                    ContentPlaceholder(icon: "folder", title: "本次没有补查到文件",
                                       message: "其余占用以启动盘容量差额显示。")
                }
                coverage(details)
            }
        }
    }

    private var categoryDetail: some View {
        let details = store.diskCategoryDetails?[category.id] as? Object
        return VStack(alignment: .leading, spacing: 18) {
            Panel {
                HStack(spacing: 24) {
                    metric("占用空间", amount: details?.number("bytes") ?? category.amount)
                    if let details {
                        Divider().frame(height: 34)
                        VStack(alignment: .leading, spacing: 5) {
                            Text("已盘点项目").font(.caption).foregroundStyle(.secondary)
                            Text(details.number("count").formatted()).font(.title.weight(.semibold)).monospacedDigit()
                        }
                    }
                }
                Text(category.id == "macos"
                     ? "来自启动盘 macOS 系统卷的整体用量。"
                     : (store.diskUsage == nil ? "来自已有的扫描索引。" : "来自已完成的启动盘盘点，按实际分配空间统计。"))
                    .font(.caption).foregroundStyle(.secondary)
            }
            if category.id == "macos" {
                APFSLayoutPanel(store: store)
                Panel {
                    Label("macOS 系统卷", systemImage: "internaldrive").font(.headline)
                    Text("系统卷以卷为单位统计。这里可在 Finder 中查看系统目录。")
                        .font(.callout).foregroundStyle(.secondary)
                    Button("查看系统目录") { NSWorkspace.shared.open(URL(fileURLWithPath: "/System")) }
                }
            } else if let details {
                breakdown(details, grouped: false)
            } else if store.needsDiskAccess {
                ContentPlaceholder(icon: "lock.shield", title: "当前访问范围有限",
                                   message: "开启完全磁盘访问权限后，重新扫描可查看此分类。")
            } else if let error = store.diskCategoryError {
                Panel {
                    Text(error).foregroundStyle(.secondary)
                    Button("重试") { store.loadDiskCategoryDetails(retry: true) }.disabled(!store.busy.isEmpty)
                }
            } else if store.diskCategoryDetails != nil {
                ContentPlaceholder(icon: "folder", title: "暂无可展开的位置", message: "重新盘点后可刷新该分类。")
            } else {
                Panel {
                    HStack(spacing: 9) {
                        ProgressView().controlSize(.small)
                        Text("正在读取盘点明细…")
                    }.font(.callout).foregroundStyle(.secondary)
                }
            }
        }
    }

    private func summary(_ details: Object?) -> some View {
        let indexedUsage = store.data["disk_usage"] as? Object
        let unclassified = indexedUsage?.rows("categories").first { $0.string("id") == "unclassified" }?.number("bytes")
        return Panel {
            HStack(alignment: .center, spacing: 24) {
                if let details {
                    metric("本次补查到的文件", amount: details.number("found_bytes"))
                    Divider().frame(height: 34)
                    metric("仍未归因", amount: details.number("remaining_bytes"))
                } else if let unclassified {
                    metric("未归类占用", amount: unclassified)
                }
                Spacer(minLength: 12)
                if store.fixtureState == nil {
                    Button(showingAPFS ? "收起 APFS" : "查看 APFS 卷与快照") {
                        showingAPFS.toggle()
                        if showingAPFS && store.startupDiskLayout == nil && store.busy.isEmpty {
                            store.call("startup_disk_layout")
                        }
                    }.buttonStyle(.bordered)
                }
                if scanning {
                    Button("停止盘点") { store.cancelDiskUsage() }
                } else if store.needsDiskAccess {
                    Button("打开系统设置") { store.openDiskAccessSettings() }
                } else {
                    Button {
                        store.call("scan_disk_usage")
                    } label: {
                        Label(details == nil ? "盘点启动盘分类" : "重新盘点", systemImage: "arrow.clockwise")
                    }.buttonStyle(.bordered).disabled(!store.busy.isEmpty)
                }
            }
            if scanning {
                HStack(spacing: 9) {
                    ProgressView().controlSize(.small)
                    Text("正在读取启动盘目录…")
                }.font(.callout).foregroundStyle(.secondary)
            } else if let error = store.diskUsageError {
                Label(error, systemImage: "exclamationmark.circle")
                    .font(.callout).foregroundStyle(.secondary)
            } else if store.needsDiskAccess {
                Text("开启完全磁盘访问权限后可盘点更多目录。")
                    .font(.callout).foregroundStyle(.secondary)
            }
            if let details {
                Text(details.number("remaining_bytes") > 0
                     ? "文件按实际分配空间统计。剩余占用可能来自 APFS 快照、其他卷、系统数据或无法读取的目录。"
                     : "文件按实际分配空间统计。")
                    .font(.caption).foregroundStyle(.secondary)
                if store.diskUsage?["allocation_overlaps"] as? Bool == true {
                    Text("APFS 共享块可能计入多个文件，分配量可能超过启动盘实际占用。")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
        }
    }

    private func breakdown(_ details: Object, grouped: Bool) -> some View {
        Panel {
            HStack {
                Label("占用细分", systemImage: "list.bullet.indent").font(.headline)
                Spacer()
                Picker("查看方式", selection: $byCategory) {
                    Text("按类别").tag(true)
                    Text("按目录").tag(false)
                }.pickerStyle(.segmented).labelsHidden().frame(width: 172)
            }
            LazyVStack(alignment: .leading, spacing: 0) {
                Divider()
                if byCategory && grouped {
                    ForEach(details.rows("categories"), id: \.detailCategory) { group in
                        categoryRows(group)
                        Divider()
                    }
                } else if byCategory {
                    typeRows(details, indent: 0)
                } else {
                    ForEach(details.rows("locations"), id: \.detailPath) { item in
                        locationRow(item, indent: 0)
                        Divider()
                    }
                }
            }
        }
    }

    private func categoryRows(_ group: Object) -> some View {
        let id = group.string("id")
        let category = InventoryCategory(id: id, amount: group.number("bytes"))
        let expanded = !collapsedGroups.contains(id)
        return VStack(alignment: .leading, spacing: 0) {
            expansionRow(category.label, item: group, expanded: expanded, color: category.color, indent: 0) {
                if expanded { collapsedGroups.insert(id) } else { collapsedGroups.remove(id) }
            }
            if expanded {
                typeRows(group, indent: 20)
            }
        }
    }

    private func typeRows(_ group: Object, indent: CGFloat) -> some View {
        ForEach(group.rows("subcategories"), id: \.detailCategory) { kind in
            let type = kind.string("id")
            let key = "\(group.string("id"))/\(type)"
            let showLocations = expandedTypes.contains(key)
            expansionRow(Self.typeNames[type] ?? "其他文件", item: kind,
                         expanded: showLocations, color: nil, indent: indent) {
                if showLocations { expandedTypes.remove(key) } else { expandedTypes.insert(key) }
            }
            if showLocations {
                ForEach(kind.rows("locations"), id: \.detailPath) { item in
                    locationRow(item, indent: indent + 22)
                }
            }
        }
    }

    private func expansionRow(_ title: String, item: Object, expanded: Bool, color: Color?,
                              indent: CGFloat, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack(spacing: 10) {
                Image(systemName: expanded ? "chevron.down" : "chevron.right")
                    .font(.system(size: 9, weight: .semibold)).frame(width: 12)
                    .foregroundStyle(.secondary)
                if let color {
                    Circle().fill(color).frame(width: 8, height: 8)
                }
                Text(title).font(color == nil ? .callout : .callout.weight(.semibold))
                Spacer(minLength: 10)
                totals(item)
            }
            .padding(.leading, indent).padding(.vertical, 9)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(title)
        .accessibilityValue("\(expanded ? "已展开" : "已折叠")，\(bytes(item.number("bytes")))，\(item.number("count").formatted()) 项")
    }

    private func locationRow(_ item: Object, indent: CGFloat) -> some View {
        let path = item.string("path")
        let app = (path as NSString).pathExtension.caseInsensitiveCompare("app") == .orderedSame
        return HStack(spacing: 10) {
            Image(systemName: app ? "macwindow" : "folder").foregroundStyle(lilac)
            Text(displayPath(path))
                .font(.callout).lineLimit(1).truncationMode(.middle).help(path)
            Spacer(minLength: 10)
            totals(item)
            FinderButton(path: path, reveal: app)
        }.padding(.leading, indent).padding(.vertical, 8)
    }

    private func totals(_ item: Object) -> some View {
        HStack(spacing: 12) {
            Text("\(item.number("count").formatted()) 项")
                .font(.caption).foregroundStyle(.secondary)
            Text(bytes(item.number("bytes")))
                .font(.callout.weight(.medium)).frame(minWidth: 76, alignment: .trailing)
        }.monospacedDigit()
    }

    @ViewBuilder
    private func coverage(_ details: Object) -> some View {
        let reasons = details["skipped_reasons"] as? Object ?? [:]
        let gaps = store.diskUsage?.number("gaps") ?? 0
        if gaps > 0 {
            Panel {
                DisclosureGroup {
                    VStack(alignment: .leading, spacing: 8) {
                        ForEach(Self.skipReasons.filter { reasons.number($0) > 0 }, id: \.self) { reason in
                            HStack {
                                Text(Self.skipNames[reason] ?? reason)
                                Spacer()
                                Text("\(reasons.number(reason).formatted()) 处").monospacedDigit()
                            }.font(.callout).foregroundStyle(.secondary)
                        }
                        let locations = details.rows("skipped_locations")
                        if !locations.isEmpty {
                            Divider()
                            Text("部分跳过的位置").font(.caption.weight(.semibold))
                            ForEach(locations.indices, id: \.self) { index in
                                let item = locations[index]
                                HStack {
                                    Text(displayPath(item.string("path")))
                                        .lineLimit(1).truncationMode(.middle).help(item.string("path"))
                                    Spacer()
                                    Text(Self.skipNames[item.string("reason")] ?? "无法读取")
                                }.font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }.padding(.top, 10)
                } label: {
                    Label("盘点范围 · 跳过 \(gaps.formatted()) 处位置", systemImage: "info.circle")
                        .font(.callout.weight(.semibold))
                }
            }
        }
    }

    private func metric(_ title: String, amount: Int64) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(title).font(.caption).foregroundStyle(.secondary)
            Text(bytes(amount)).font(.title.weight(.semibold)).monospacedDigit()
        }
    }

    private static let typeNames = [
        "archives": "压缩归档", "installers": "安装包与磁盘映像", "pdf": "PDF",
        "office": "办公文档与电子书", "text": "文本与表格数据", "image": "图片",
        "audio": "音频", "video": "视频", "caches": "缓存与临时文件", "logs": "日志",
        "app_support": "应用支持文件", "containers": "应用容器", "shared_containers": "共享容器",
        "developer": "开发工具数据", "cloud": "本地同步数据", "preferences": "偏好设置",
        "library_other": "其他资源库文件", "dependencies": "依赖与包缓存", "build": "构建产物",
        "git": "Git 仓库数据", "databases": "数据库文件", "app_bundle": "应用包文件",
        "weights": "模型权重", "model_support": "模型支持文件",
        "virtual_disks": "虚拟机磁盘", "device_backups": "设备备份", "simulators": "模拟器数据",
    ]
    private static let skipReasons = ["timeout", "permission", "unreadable", "changed", "excluded", "volume", "depth"]
    private static let skipNames = [
        "timeout": "读取超时", "permission": "访问受限", "unreadable": "无法读取", "changed": "位置已变化",
        "excluded": "排除位置", "volume": "其他卷", "depth": "目录层级超出扫描范围",
    ]
}

private struct APFSLayoutPanel: View {
    @ObservedObject var store: Store

    var body: some View {
        let layout = store.startupDiskLayout
        if store.fixtureState == nil {
            Panel {
                HStack {
                    Label("APFS 卷与快照", systemImage: "externaldrive.connected.to.line.below").font(.headline)
                    Spacer()
                    if store.busy == "startup_disk_layout" { ProgressView().controlSize(.small) }
                    Button(layout == nil ? "读取 APFS 信息" : "刷新 APFS 信息") {
                        store.call("startup_disk_layout")
                    }.disabled(!store.busy.isEmpty)
                }
                if let layout {
                    switch layout.string("status") {
                    case "ok":
                        layoutContents(layout)
                    case "isolated":
                        Text("隔离环境不读取启动盘 APFS 信息。").font(.callout).foregroundStyle(.secondary)
                    default:
                        Text("暂时无法读取启动盘 APFS 容器信息。").font(.callout).foregroundStyle(.secondary)
                    }
                } else {
                    Text("查看启动盘容器内的系统卷、数据卷、辅助卷和快照。")
                        .font(.callout).foregroundStyle(.secondary)
                }
            }
        }
    }

    private func layoutContents(_ layout: Object) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("启动容器 \(layout.string("container"))").font(.callout.weight(.medium))
                Spacer()
                if let total = layout["total_bytes"] as? NSNumber, let free = layout["free_bytes"] as? NSNumber {
                    Text("\(bytes(free.int64Value)) 可用 / \(bytes(total.int64Value))")
                        .font(.callout).monospacedDigit()
                }
            }
            Text("容器内各卷共享可用空间。卷占用与快照数字可能重叠，盘点差额仍单独统计。")
                .font(.caption).foregroundStyle(.secondary)
            if layout.number("observed_at") > 0 {
                let date = Date(timeIntervalSince1970: Double(layout.number("observed_at")))
                Text("读取于 \(date.formatted(date: .omitted, time: .shortened))")
                    .font(.caption).foregroundStyle(.secondary)
            }
            ForEach(layout.rows("volumes"), id: \.apfsDevice) { volume in
                Divider()
                volumeRow(volume)
            }
        }
    }

    private func volumeRow(_ volume: Object) -> some View {
        let snapshots = volume.rows("snapshots")
        let name = volume.string("name")
        let scope = volume.string("scope")
        let roles = volume.paths("roles").map { Self.roleNames[$0] ?? $0 }.joined(separator: "、")
        let role = scope == "data" ? "启动数据卷" : scope == "system" ? "启动系统卷" : roles.isEmpty ? "同容器其他卷" : roles
        return VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 10) {
                Image(systemName: "internaldrive").foregroundStyle(lilac)
                VStack(alignment: .leading, spacing: 4) {
                    Text(name.isEmpty ? volume.apfsDevice : name).font(.callout.weight(.medium))
                    Text("\(role) · \(volume.apfsDevice)").font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                if let amount = volume["used_bytes"] as? NSNumber {
                    Text(bytes(amount.int64Value)).monospacedDigit()
                } else {
                    Text("占用未报告").font(.caption).foregroundStyle(.secondary)
                }
            }
            if !snapshots.isEmpty {
                DisclosureGroup("\(volume.number("snapshot_count").formatted()) 份快照") {
                    VStack(alignment: .leading, spacing: 7) {
                        ForEach(snapshots.indices, id: \.self) { index in
                            snapshotRow(snapshots[index], index: index)
                        }
                        if volume.number("snapshot_count") > Int64(snapshots.count) {
                            Text("显示系统返回的前 \(snapshots.count) 份快照。").font(.caption)
                        }
                    }.padding(.top, 6)
                }.font(.caption).padding(.leading, 24)
            } else if scope != "auxiliary" {
                Text(volume.string("snapshot_status") == "ok" ? "此卷未报告快照" : "快照信息暂不可读")
                    .font(.caption).foregroundStyle(.secondary).padding(.leading, 24)
            }
        }
    }

    private func snapshotRow(_ item: Object, index: Int) -> some View {
        let name = item.string("name")
        return HStack {
            Text(name.isEmpty ? "快照 \(index + 1)" : name).lineLimit(1).truncationMode(.middle).help(name)
            Spacer(minLength: 12)
            if let purgeable = item["purgeable"] as? Bool {
                Text(purgeable ? "系统标记可清除" : "系统标记保留")
            }
            if let privateBytes = item["private_bytes"] as? NSNumber {
                Text("独占 \(bytes(privateBytes.int64Value))").monospacedDigit()
            } else {
                Text("独占容量未报告")
            }
        }.font(.caption).foregroundStyle(.secondary)
    }

    private static let roleNames = [
        "Data": "数据卷", "System": "系统卷", "Preboot": "预启动卷", "Recovery": "恢复卷",
        "VM": "虚拟内存卷", "Update": "更新卷", "Backup": "备份卷",
    ]
}

private extension Object {
    var apfsDevice: String { string("device") }
    var detailPath: String { string("path") }
    var detailCategory: String { string("id") }
}
