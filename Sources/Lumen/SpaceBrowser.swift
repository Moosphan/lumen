import SwiftUI
import AppKit

private struct SpaceNode: Identifiable {
    let raw: Object
    var id: String { raw.string("path") }
    var name: String { raw.string("name") }
    var amount: Int64 { raw.number("bytes") }
    var directory: Bool { raw["directory"] as? Bool == true }
    var partial: Bool { raw["partial"] as? Bool == true }
    var link: Bool { raw["link"] as? Bool == true }
    var application: Bool { directory && name.lowercased().hasSuffix(".app") }
    var icon: String { application ? "app" : directory ? "folder" : link ? "link" : "doc" }

    init(raw: Object) { self.raw = raw }

    init(ranked raw: Object) {
        var node = raw
        node["name"] = URL(fileURLWithPath: raw.string("path")).lastPathComponent
        self.raw = node
    }
}

private struct SpaceLevel {
    let path: String
    let scope: String
    let snapshot: String
    let amount: Int64
    let scopeAmount: Int64
    let scopeGaps: Int64
    let volume: Object?
    let largestFiles: [SpaceNode]
    let largestNextOffset: Int?
    let children: [SpaceNode]
    let gaps: Int64
    let indexedAt: Date?

    init(_ raw: Object) {
        path = raw.string("path")
        scope = raw.string("scope")
        snapshot = raw.string("snapshot")
        amount = raw.number("bytes")
        scopeAmount = raw.number("scope_bytes")
        scopeGaps = raw.number("scope_gaps")
        volume = raw["volume"] as? Object
        largestFiles = raw.rows("largest_files").map(SpaceNode.init(ranked:))
        largestNextOffset = raw["largest_next_offset"] as? Int
        children = raw.rows("children").map(SpaceNode.init(raw:))
        gaps = raw.number("gaps")
        indexedAt = (raw["indexed_at"] as? NSNumber).map { Date(timeIntervalSince1970: $0.doubleValue) }
    }
}

private struct MountedLocation: Identifiable, Sendable {
    let id: String
    let name: String

    static func read() -> [MountedLocation] {
        let keys: Set<URLResourceKey> = [.volumeNameKey, .volumeIsInternalKey, .volumeIsLocalKey]
        let urls = FileManager.default.mountedVolumeURLs(includingResourceValuesForKeys: Array(keys), options: [.skipHiddenVolumes])
        return (urls ?? []).compactMap { url -> MountedLocation? in
            guard url.path.hasPrefix("/Volumes/"),
                  let info = try? url.resourceValues(forKeys: keys),
                  info.volumeIsLocal == true, info.volumeIsInternal == false else { return nil }
            return MountedLocation(id: url.path, name: info.volumeName ?? url.lastPathComponent)
        }.sorted { $0.name.localizedStandardCompare($1.name) == .orderedAscending }
    }
}

struct SpaceBrowser: View {
    @ObservedObject var store: Store
    let canvasHeight: CGFloat
    let didOpenLevel: () -> Void
    let reviewMedia: (MediaReviewGroup) -> Void
    let review: (String, Bool) -> Void
    @State private var trail: [String] = []
    @State private var current: SpaceLevel?
    @State private var levels: [String: SpaceLevel] = [:]
    @State private var selection: String?
    @State private var filter = "全部"
    @State private var plan: BatchPreview?
    @State private var enrollment: String?
    @State private var rankedPreview: SpaceNode?
    @State private var comparison: MediaReviewGroup?
    @State private var showMedia = false
    @State private var mounted: [MountedLocation] = []
    @State private var mountedQuery = UUID()
    @State private var pendingScope: String?
    @State private var disconnected: String?
    @State private var requestID = UUID()

    private var listsMountedVolumes: Bool {
        store.fixtureState == nil && ProcessInfo.processInfo.environment["LUMEN_INVENTORY_HOME"] == nil
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 10) {
                Button { goBack() } label: { Image(systemName: "chevron.left") }
                    .disabled(trail.count < 2 || !store.busy.isEmpty).help("返回上一级")
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 7) {
                        ForEach(Array(trail.enumerated()), id: \.offset) { index, path in
                            if index > 0 { Image(systemName: "chevron.right").font(.caption2).foregroundStyle(.tertiary) }
                            Button(shortName(path)) {
                                load(path, nextTrail: Array(trail.prefix(index + 1)))
                            }.buttonStyle(.plain)
                                .foregroundStyle(index == trail.count - 1 ? Color.primary : lilac)
                                .disabled(!store.busy.isEmpty)
                                .help(displayPath(path))
                        }
                    }.font(.callout.weight(.medium)).padding(.vertical, 4)
                }
                Spacer(minLength: 0)
                if store.busy == "size_tree" {
                    Button("停止") { store.cancelSpaceAnalysis() }
                } else {
                    Button { load(trail.last, refresh: true) } label: {
                        Image(systemName: "arrow.clockwise")
                    }.help("重新盘点当前范围").disabled(!store.busy.isEmpty || disconnected != nil)
                }
                if store.fixtureState == nil {
                    Menu("位置") {
                        Button("个人目录") { loadRoot(nil) }
                        Button("应用程序") { loadRoot("/Applications") }
                        Button("启动盘数据卷") { loadRoot("/System/Volumes/Data") }
                        if !mounted.isEmpty {
                            Section("已挂载外置卷") {
                                ForEach(mounted) { volume in
                                    Button(volume.name) { loadRoot(volume.id) }
                                }
                            }
                        }
                        Button("选择目录或磁盘…") { chooseLocation() }
                    }.fixedSize().disabled(!store.busy.isEmpty)
                }
            }
            if let current {
                if store.busy == "size_tree" {
                    ProgressView("正在打开目录…").controlSize(.small).foregroundStyle(.secondary)
                }
                scopeSummary(current)
                browser(current)
                if !current.largestFiles.isEmpty {
                    SpaceFileRanking(store: store, level: current, preview: { rankedPreview = $0 }, review: clean) {
                        load(trail.last, refresh: true)
                    }.id(current.snapshot)
                }
                if !current.scope.hasPrefix("/Volumes/") { mediaInventory }
            } else if let disconnected {
                Panel {
                    Label("磁盘已断开", systemImage: "externaldrive.badge.xmark").font(.headline)
                    Text(displayPath(disconnected)).font(.callout).foregroundStyle(.secondary)
                    Button("返回个人目录") { loadRoot(nil) }.disabled(!store.busy.isEmpty)
                }
            } else if store.busy == "size_tree" {
                Panel {
                    ProgressView("正在统计目录与子目录的占用…").controlSize(.small)
                    Text("读取各级目录的大小和名称。").font(.callout).foregroundStyle(.secondary)
                }
            } else {
                ContentPlaceholder(icon: "chart.bar.xaxis", title: "查看占用空间最多的位置",
                                   message: "从个人目录开始，或选择任意可访问的目录和磁盘。")
                Button("盘点个人目录") { loadRoot(nil) }.buttonStyle(.borderedProminent).disabled(!store.busy.isEmpty)
            }
        }
        .task {
            refreshMounted()
            if current == nil && disconnected == nil { loadRoot(nil) }
        }
        .onReceive(NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.didMountNotification)) { _ in
            refreshMounted()
        }
        .onReceive(NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.didUnmountNotification)) { note in
            volumeDidUnmount(note)
        }
        .onDisappear { store.cancelSpaceAnalysis() }
        .onChange(of: store.data.string("scan_id")) { _ in
            levels.removeAll()
            if current != nil { load(trail.last) }
        }
        .sheet(item: $plan) { batch in
            PreviewSheet(preview: batch) {
                store.call("run", ["paths": batch.files.map(\.path), "action": batch.action, "scan_id": batch.scanID])
            }
        }
        .sheet(item: $rankedPreview) { file in
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Text(file.name).font(.headline).lineLimit(1)
                    Spacer()
                    Button("完成") { rankedPreview = nil }.keyboardShortcut(.cancelAction)
                }
                MediaPreview(path: file.id)
            }.padding(16).frame(width: 640, height: 430)
        }
        .sheet(item: $comparison) { group in
            MediaComparisonView(group: group)
        }
        .onChange(of: store.data.string("scan_id")) { _ in comparison = nil }
        .confirmationDialog("加入清理审阅", isPresented: Binding(get: { enrollment != nil }, set: { if !$0 { enrollment = nil } }),
                            titleVisibility: .visible, presenting: enrollment) { path in
            Button("加入并扫描") { review(path, true) }
            Button("取消", role: .cancel) { }
        } message: { path in
            Text("将「\(displayPath(path))」加入扫描范围。扫描会检查文件归属及引用，再显示可审阅的项目。")
        }
    }

    private func scopeSummary(_ level: SpaceLevel) -> some View {
        HStack(spacing: 12) {
            Label("盘点范围 · \(shortName(level.scope))", systemImage: "externaldrive")
                .font(.callout.weight(.medium)).lineLimit(1).help(displayPath(level.scope))
            Spacer(minLength: 6)
            Text("已盘点 \(bytes(level.scopeAmount))")
            if let volume = level.volume, volume.number("total_bytes") > 0 {
                Divider().frame(height: 12)
                Text("所在卷 \(bytes(volume.number("free_bytes"))) 可用 / \(bytes(volume.number("total_bytes")))")
            }
        }.font(.caption).monospacedDigit().foregroundStyle(.secondary)
    }

    private var mediaInventory: some View {
        Panel {
            Button { showMedia.toggle() } label: {
                HStack(spacing: 9) {
                    Image(systemName: showMedia ? "chevron.down" : "chevron.right").font(.caption.weight(.semibold))
                    Text("已索引的媒体与引用").font(.headline)
                    Spacer()
                }.contentShape(Rectangle())
            }.buttonStyle(.plain).accessibilityLabel("已索引的媒体与引用")
                .accessibilityValue(showMedia ? "已展开" : "已收起")
            if showMedia {
                VStack(alignment: .leading, spacing: 10) {
                    Text("按扫描范围统计。完全相同的副本来自深度扫描。")
                        .font(.caption).foregroundStyle(.secondary)
                    if store.inventory.mediaGroups.isEmpty {
                        Text("当前扫描未索引媒体文件。").font(.callout).foregroundStyle(.secondary)
                    }
                    ForEach(store.inventory.mediaGroups) { group in
                        let title = MediaReviewGroup.titles[group.id] ?? group.id
                        HStack(spacing: 10) {
                            Image(systemName: MediaReviewGroup.icons[group.id] ?? "doc").foregroundStyle(lilac).frame(width: 21)
                            VStack(alignment: .leading, spacing: 3) {
                                Text(title).font(.callout.weight(.medium))
                                Text("\(group.identities) 项 · \(group.referenced) 项有引用 · \(group.exactCopies) 组相同内容")
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                            Spacer()
                            Text(bytes(group.allocated)).monospacedDigit()
                            if group.identities > 1 && MediaComparison.Kind(rawValue: group.id) != nil {
                                Button("比对相似\(title)") { comparison = group }.disabled(!store.busy.isEmpty)
                            }
                            CleanupIcon(title: "审阅\(title)分组") { reviewMedia(group) }
                        }
                    }
                }
            }
        }
    }

    private func browser(_ level: SpaceLevel) -> some View {
        let rows = level.children.filter { filter == "全部" || $0.directory == (filter == "文件夹") }
        let navigator = trail.dropLast().last.flatMap { levels[$0] } ?? level
        let folders = navigator.children.filter { $0.directory && !$0.application }
        return HStack(alignment: .top, spacing: 14) {
            directoryRail(level, folders: folders, siblings: navigator.path != level.path)
                .frame(width: 176)
            VStack(alignment: .leading, spacing: 12) {
                HStack(alignment: .top, spacing: 10) {
                    VStack(alignment: .leading, spacing: 5) {
                        Text(shortName(level.path)).font(.system(size: 21, weight: .semibold))
                            .lineLimit(1).truncationMode(.middle).help(displayPath(level.path))
                        Text("\(rows.count.formatted()) 项 · \(bytes(rows.reduce(0) { $0 + $1.amount }))")
                            .font(.callout.monospacedDigit()).foregroundStyle(.secondary)
                    }
                    Spacer(minLength: 4)
                    Menu(filter) {
                        ForEach(["全部", "文件夹", "文件"], id: \.self) { category in
                            Button(category) { filter = category }
                        }
                    }.fixedSize().accessibilityLabel("筛选项目")
                }
                if level.gaps > 0 {
                    Label("\(level.gaps.formatted()) 处未能读取或位于其他卷", systemImage: "info.circle")
                        .font(.caption).foregroundStyle(.secondary)
                }
                if let selection, let node = rows.first(where: { $0.id == selection }) {
                    HStack(spacing: 8) {
                        Label(node.name, systemImage: node.icon).textSelection(.enabled)
                            .fixedSize(horizontal: false, vertical: true)
                        Spacer()
                        FinderButton(path: node.id, reveal: true)
                        CleanupIcon(title: "审阅此文件") { clean(node) }.disabled(!store.busy.isEmpty || node.link)
                    }.font(.callout).padding(9).background(lilac.opacity(0.07), in: RoundedRectangle(cornerRadius: 8))
                }
                if rows.isEmpty {
                    ContentPlaceholder(icon: "folder", title: "当前没有匹配的项目", message: "调整筛选或选择其他目录。")
                } else {
                    HStack {
                        Text("空间分布").font(.callout.weight(.semibold))
                        Spacer()
                        if let time = level.indexedAt {
                            Label(time.formatted(date: .omitted, time: .shortened), systemImage: "clock")
                                .font(.caption).foregroundStyle(.secondary).help("占用快照时间，重新盘点可更新")
                        }
                    }.padding(.top, 2)
                    distribution(rows, total: level.amount)
                }
            }
            .padding(15).frame(maxWidth: .infinity, alignment: .leading)
            .background(surface, in: RoundedRectangle(cornerRadius: 14))
            .disabled(!store.busy.isEmpty)
        }
    }

    @ViewBuilder private func distribution(_ rows: [SpaceNode], total: Int64) -> some View {
        let featured = rows.count >= 6 ? 2 : 0
        if featured > 0 {
            LazyVGrid(columns: [GridItem(.flexible(), spacing: 8), GridItem(.flexible())], spacing: 8) {
                ForEach(rows.prefix(featured)) { node in tile(node, total: total, featured: true) }
            }
        }
        LazyVGrid(columns: [GridItem(.adaptive(minimum: 145), spacing: 8)], spacing: 8) {
            ForEach(rows.dropFirst(featured)) { node in tile(node, total: total, featured: false) }
        }
    }

    private func tile(_ node: SpaceNode, total: Int64, featured: Bool) -> some View {
        SpaceTileView(node: node, share: Double(node.amount) / Double(max(1, total)), featured: featured,
                      selected: selection == node.id, open: { open(node) }, clean: { clean(node) })
    }

    private func directoryRail(_ level: SpaceLevel, folders: [SpaceNode], siblings: Bool) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(siblings ? "同级目录" : "目录").font(.callout.weight(.semibold)).padding(.horizontal, 8)
            if folders.isEmpty {
                Text("当前没有子目录").font(.caption).foregroundStyle(.secondary).padding(.horizontal, 8)
            }
            ScrollView {
                LazyVStack(spacing: 3) {
                    ForEach(folders) { folder in
                        let selected = level.path == folder.id
                        Button {
                            let parentTrail = siblings ? Array(trail.dropLast()) : trail
                            load(folder.id, nextTrail: parentTrail + [folder.id])
                        } label: {
                            HStack(spacing: 8) {
                                Image(systemName: selected ? "folder.fill" : "folder").foregroundStyle(lilac)
                                VStack(alignment: .leading, spacing: 3) {
                                    Text(folder.name).font(.callout.weight(.medium)).lineLimit(1).truncationMode(.middle)
                                    Text(bytes(folder.amount)).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                                }
                                Spacer(minLength: 0)
                                Image(systemName: "chevron.right").font(.caption2).foregroundStyle(.secondary)
                            }
                            .padding(.vertical, 8).padding(.horizontal, 8)
                            .background(lilac.opacity(selected ? 0.14 : 0), in: RoundedRectangle(cornerRadius: 7))
                            .contentShape(Rectangle())
                        }.buttonStyle(.plain).disabled(selected || !store.busy.isEmpty)
                            .help(displayPath(folder.id)).accessibilityLabel("浏览目录 \(folder.name)")
                    }
                }
            }.frame(maxHeight: canvasHeight + 40)
        }.padding(9).padding(.vertical, 5)
            .background(surface, in: RoundedRectangle(cornerRadius: 12))
    }

    private func shortName(_ path: String) -> String {
        if path == "/System/Volumes/Data" { return "启动盘数据卷" }
        return URL(fileURLWithPath: path).lastPathComponent
    }

    private func loadRoot(_ path: String?) {
        guard store.busy.isEmpty else { return }
        levels.removeAll()
        current = nil
        trail = []
        disconnected = nil
        load(path, nextTrail: [])
    }

    private func goBack() {
        let parentTrail = Array(trail.dropLast())
        load(parentTrail.last, nextTrail: parentTrail)
    }

    private func navigate(_ node: SpaceNode) {
        load(node.id, nextTrail: trail + [node.id])
    }

    private func open(_ node: SpaceNode) {
        guard store.busy.isEmpty else { return }
        if node.directory { navigate(node) }
        else { selection = node.id }
    }

    private func load(_ path: String?, refresh: Bool = false, nextTrail: [String]? = nil) {
        guard store.busy.isEmpty else { return }
        selection = nil
        let requestedTrail = nextTrail ?? trail
        if !refresh, let path, let cached = levels[path] {
            show(cached, trail: requestedTrail)
            return
        }
        var request: Object = ["refresh": refresh]
        if let path { request["path"] = path }
        let scope = requestedTrail.first ?? path
        if let scope { request["scope"] = scope }
        let id = UUID()
        requestID = id
        pendingScope = scope
        store.call("size_tree", request) { value in
            guard requestID == id else { return }
            pendingScope = nil
            let level = SpaceLevel(value)
            if current?.snapshot != level.snapshot { levels.removeAll() }
            if levels.count >= 16, let expired = levels.keys.first(where: { !requestedTrail.contains($0) }) {
                levels.removeValue(forKey: expired)
            }
            levels[level.path] = level
            show(level, trail: requestedTrail)
        }
    }

    private func show(_ level: SpaceLevel, trail requestedTrail: [String]) {
        trail = requestedTrail.last == level.path ? requestedTrail : [level.path]
        current = level
        didOpenLevel()
    }

    private func refreshMounted() {
        guard listsMountedVolumes else { return }
        let id = UUID()
        mountedQuery = id
        Task {
            let result = await Task.detached(priority: .utility) { MountedLocation.read() }.value
            if mountedQuery == id { mounted = result }
        }
    }

    private func volumeDidUnmount(_ note: Notification) {
        let url = note.userInfo?[NSWorkspace.volumeURLUserInfoKey] as? URL
        let mount = url?.path ?? note.userInfo?["NSDevicePath"] as? String
        if let mount { mounted.removeAll { $0.id == mount } }
        refreshMounted()
        guard let mount else { return }
        let roots = [current?.scope, pendingScope].compactMap { $0 }
        guard roots.contains(where: { $0 == mount || $0.hasPrefix(mount + "/") }) else { return }
        requestID = UUID()
        pendingScope = nil
        current = nil
        trail = []
        levels.removeAll()
        selection = nil
        rankedPreview = nil
        plan = nil
        enrollment = nil
        disconnected = mount
        store.cancelSpaceAnalysis()
    }

    private func chooseLocation() {
        let picker = NSOpenPanel()
        picker.title = "选择要盘点的目录或磁盘"
        picker.canChooseFiles = false
        picker.canChooseDirectories = true
        if picker.runModal() == .OK { loadRoot(picker.url?.resolvingSymlinksInPath().path) }
    }

    private func clean(_ node: SpaceNode) {
        if !node.directory, let entry = store.files.first(where: { $0.path == node.id }) {
            if ["safe", "review"].contains(entry.decision) {
                plan = BatchPreview(action: "quarantine", files: [entry], batch: nil, scanID: store.data.string("scan_id"))
            } else {
                review(node.id, false)
            }
        } else if store.files.contains(where: { $0.path.hasPrefix(node.id + "/") }) {
            review(node.id, false)
        } else if store.fixtureState == nil {
            let directory = node.directory ? node.id : URL(fileURLWithPath: node.id).deletingLastPathComponent().path
            guard directory != "/", !directory.hasPrefix("/System/"), !directory.hasPrefix("/Applications/") else {
                store.error = "此位置可查看占用和 Finder 路径。"
                return
            }
            enrollment = directory
        }
    }
}

private struct SpaceFileRanking: View {
    @ObservedObject var store: Store
    let level: SpaceLevel
    let preview: (SpaceNode) -> Void
    let review: (SpaceNode) -> Void
    let refresh: () -> Void

    private enum SizeBand: String, CaseIterable {
        case any = "不限大小", small = "小于 100 MB", medium = "100 MB 至 1 GB", large = "1 GB 及以上"

        var bounds: [String: Int] {
            switch self {
            case .any: [:]
            case .small: ["max_bytes": 100_000_000]
            case .medium: ["min_bytes": 100_000_000, "max_bytes": 1_000_000_000]
            case .large: ["min_bytes": 1_000_000_000]
            }
        }
    }

    private enum Modified: String, CaseIterable {
        case any = "不限时间", week = "近 7 天", month = "近 30 天", older = "90 天前"

        func bounds() -> [String: Int] {
            let days: Int
            switch self {
            case .any: return [:]
            case .week: days = 7
            case .month: days = 30
            case .older: days = 90
            }
            let now = Date()
            let cutoff = Calendar.current.date(byAdding: .day, value: -days, to: now) ?? now
            return [self == .older ? "modified_before" : "modified_since": Int(cutoff.timeIntervalSince1970)]
        }
    }

    private struct Page {
        let files: [SpaceNode]
        let next: Int?
    }

    @State private var expanded = false
    @State private var size = SizeBand.any
    @State private var modified = Modified.any
    @State private var bounds: [String: Int] = [:]
    @State private var page: Page?
    @State private var stale = false

    var body: some View {
        let files = page?.files ?? level.largestFiles
        let next = page == nil ? level.largestNextOffset : page?.next
        let count = "已显示 \(files.count.formatted()) 项"
        Panel {
            Button { expanded.toggle() } label: {
                HStack(spacing: 9) {
                    Image(systemName: expanded ? "chevron.down" : "chevron.right").font(.caption.weight(.semibold))
                    Text("大文件排行").font(.headline)
                    Spacer()
                    if !stale && !files.isEmpty {
                        Text(count).font(.caption).foregroundStyle(.secondary)
                    }
                }.contentShape(Rectangle())
            }.buttonStyle(.plain).accessibilityLabel("大文件排行")
                .accessibilityValue(expanded ? "已展开，\(stale ? "盘点已失效" : count)" : "已收起")
            if expanded {
                if stale {
                    Text("此盘点快照已失效。重新盘点后可继续筛选。").foregroundStyle(.secondary)
                    Button("重新盘点此范围", action: refresh).disabled(!store.busy.isEmpty)
                } else {
                    filters
                    let gaps = level.scopeGaps > 0 ? " · \(level.scopeGaps.formatted()) 处未读取或位于其他卷" : ""
                    Text("\(displayPath(level.scope)) · 按实际占用从大到小\(gaps)")
                        .font(.caption).foregroundStyle(.secondary)
                    if store.busy == "space_file_ranking" {
                        ProgressView("正在筛选…").controlSize(.small)
                    }
                    if files.isEmpty {
                        Text("没有符合筛选条件的文件").font(.callout).foregroundStyle(.secondary)
                    } else {
                        LazyVStack(spacing: 8) {
                            ForEach(files) { file in
                                Divider()
                                row(file)
                            }
                        }
                    }
                    if let next {
                        Button("加载更多") { load(size, modified, offset: next) }.disabled(!store.busy.isEmpty)
                    }
                }
            }
        }
    }

    private var filters: some View {
        VStack(alignment: .leading, spacing: 7) {
            choices("大小", options: SizeBand.allCases, selected: size) { load($0, modified) }
            choices("修改时间", options: Modified.allCases, selected: modified) { load(size, $0) }
        }.disabled(!store.busy.isEmpty)
    }

    private func choices<Value: RawRepresentable & Hashable>(_ label: String, options: [Value], selected: Value,
                                                            choose: @escaping (Value) -> Void) -> some View where Value.RawValue == String {
        HStack(spacing: 6) {
            Text(label).foregroundStyle(.secondary).frame(width: 54, alignment: .leading)
            ForEach(options, id: \.self) { option in
                Button(option.rawValue) { choose(option) }
                    .buttonStyle(.bordered).controlSize(.small)
                    .tint(option == selected ? lilac : .secondary)
                    .accessibilityAddTraits(option == selected ? .isSelected : [])
            }
        }.font(.caption)
    }

    private func row(_ file: SpaceNode) -> some View {
        let date = Date(timeIntervalSince1970: Double(file.raw.number("modified")))
        return HStack(spacing: 10) {
            Image(systemName: file.icon).foregroundStyle(lilac)
            VStack(alignment: .leading, spacing: 3) {
                Text(file.name).font(.callout.weight(.medium))
                Text(displayPath(file.id)).font(.caption).foregroundStyle(.secondary)
            }.lineLimit(1).truncationMode(.middle).help(displayPath(file.id))
            Spacer(minLength: 8)
            VStack(alignment: .trailing, spacing: 3) {
                Text(bytes(file.amount)).monospacedDigit()
                Text(date, format: .dateTime.year().month().day())
                    .font(.caption).foregroundStyle(.secondary).accessibilityLabel("修改日期")
                    .accessibilityValue(date.formatted(date: .abbreviated, time: .omitted))
            }.fixedSize()
            Button { preview(file) } label: { Image(systemName: "eye") }
                .buttonStyle(.borderless).accessibilityLabel("预览\(file.name)")
            FinderButton(path: file.id, reveal: true)
            CleanupIcon(title: "审阅\(file.name)") { review(file) }.disabled(!store.busy.isEmpty)
        }
    }

    private func load(_ size: SizeBand, _ modified: Modified, offset: Int = 0) {
        guard store.busy.isEmpty else { return }
        let requested = offset == 0 ? size.bounds.merging(modified.bounds(), uniquingKeysWith: { first, _ in first }) : bounds
        var args: Object = ["scope": level.scope, "snapshot": level.snapshot, "offset": offset]
        for (key, value) in requested { args[key] = value }
        store.call("space_file_ranking", args) { raw in
            guard raw.string("status") == "ready" else {
                stale = true
                return
            }
            self.size = size
            self.modified = modified
            bounds = requested
            let newFiles = raw.rows("files").map(SpaceNode.init(ranked:))
            let previous = offset == 0 ? [] : page?.files ?? level.largestFiles
            page = Page(files: previous + newFiles, next: raw["next_offset"] as? Int)
        }
    }
}

private struct SpaceTileView: View {
    let node: SpaceNode
    let share: Double
    let featured: Bool
    let selected: Bool
    let open: () -> Void
    let clean: () -> Void
    @State private var hovered = false

    var body: some View {
        let tint = node.directory ? lilac : Color(red: 0.42, green: 0.78, blue: 0.80)
        let shape = RoundedRectangle(cornerRadius: 9)
        Button(action: open) {
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    if node.application {
                        Image(nsImage: NSWorkspace.shared.icon(forFile: node.id)).resizable().scaledToFit()
                            .frame(width: 22, height: 22)
                    } else {
                        Image(systemName: node.icon).font(.system(size: 16, weight: .medium))
                            .foregroundStyle(tint).frame(height: 22)
                    }
                    Spacer(minLength: 6)
                    Text(share.formatted(.percent.precision(.fractionLength(1))))
                        .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                }
                if featured { Spacer(minLength: 4) }
                Text(node.name).font(.system(size: featured ? 16 : 13, weight: .semibold))
                    .fixedSize(horizontal: false, vertical: true)
                Text(bytes(node.amount) + (node.partial ? "+" : ""))
                    .font(.system(size: featured ? 16 : 12, weight: .medium).monospacedDigit())
                    .foregroundStyle(.secondary)
                ProportionBar(value: share, color: tint.opacity(0.85))
            }
            .padding(featured ? 14 : 11)
            .frame(maxWidth: .infinity, minHeight: featured ? 138 : 105, alignment: .topLeading)
            .background(tint.opacity(selected ? 0.26 : hovered ? 0.18 : featured ? 0.11 : 0.07), in: shape)
            .overlay { shape.strokeBorder(tint.opacity(selected ? 0.75 : hovered ? 0.42 : 0.15)) }
            .contentShape(shape)
        }.buttonStyle(.plain)
            .onHover { hovered = $0 }
            .help("\(displayPath(node.id)) · \(bytes(node.amount))")
            .accessibilityLabel(node.name).accessibilityValue(bytes(node.amount))
            .contextMenu {
                Button("在 Finder 中显示") {
                    NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: node.id)])
                }
                Button("审阅清理项目", action: clean).disabled(node.link)
            }
    }
}
