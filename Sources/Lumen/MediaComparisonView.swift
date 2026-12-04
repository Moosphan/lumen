import SwiftUI

private struct ComparisonFile: Identifiable, Sendable {
    let input: MediaComparison.Input
    let name: String
    let folder: String
    let duplicate: String
    let references: [String]
    let projects: [String]
    let reason: String
    let decision: String
    let role: String?
    var id: String { input.path }

    init?(_ entry: Entry) {
        let row = entry.raw
        guard entry.size > 0, let kind = MediaComparison.Kind(rawValue: row.string("kind")),
              row["mtime_ns"] is NSNumber, row["ctime_ns"] is NSNumber, row.number("ino") != 0 else { return nil }
        let stamp = MediaComparison.Stamp(device: row.number("dev"), inode: row.number("ino"), bytes: entry.size,
                                          modified: row.number("mtime_ns"), changed: row.number("ctime_ns"))
        input = MediaComparison.Input(path: entry.path, kind: kind, stamp: stamp)
        name = entry.name
        folder = URL(fileURLWithPath: entry.path).deletingLastPathComponent().path
        duplicate = row.string("duplicate_group")
        references = row.paths("refs")
        projects = row.paths("projects")
        reason = entry.reason
        decision = entry.decision
        role = Self.roleHint(for: entry.path)
    }

    private static func roleHint(for path: String) -> String? {
        let tokens = Set(path.lowercased().split { !$0.isLetter && !$0.isNumber }.map(String.init))
        let hints: [(keys: Set<String>, label: String)] = [
            (["proxy", "proxies", "代理"], "代理素材"), (["export", "exports", "deliverables", "交付", "导出"], "交付素材"),
            (["source", "sources", "original", "originals", "raw", "原片", "原素材"], "源素材")
        ]
        let matching = hints.filter { !tokens.isDisjoint(with: $0.keys) }
        return matching.count == 1 ? matching.first?.label : nil
    }
}

private struct ComparisonMatch: Identifiable, Sendable {
    let file: ComparisonFile
    let distance: Double
    var id: String { file.id }
}

struct MediaComparisonView: View {
    let group: MediaReviewGroup
    @Environment(\.dismiss) private var dismiss
    @State private var library: [ComparisonFile] = []
    @State private var loaded = false
    @State private var query = ""
    @State private var libraryLimit = 200
    @State private var reference: ComparisonFile?
    @State private var includeOtherFolders = false
    @State private var candidates: [ComparisonFile] = []
    @State private var matches: [ComparisonMatch] = []
    @State private var selected: ComparisonMatch?
    @State private var checked = 0
    @State private var skipped = 0
    @State private var sourceSample: MediaComparison.Sample?
    @State private var matchSample: MediaComparison.Sample?
    @State private var frame = 1
    @State private var failure: String?
    @State private var previewError = false
    @State private var scan: Task<Void, Never>?
    @State private var generation = UUID()

    private var title: String { MediaReviewGroup.titles[group.id] ?? "媒体" }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(alignment: .firstTextBaseline) {
                Text("相似\(title)比对").font(.title2.bold())
                Spacer()
                Button("完成") { dismiss() }.keyboardShortcut(.cancelAction)
            }
            HStack(alignment: .top, spacing: 14) {
                chooser.frame(width: 230)
                Divider()
                ScrollView {
                    VStack(alignment: .leading, spacing: 12) {
                        if let reference { inspector(reference) }
                        else {
                            ContentPlaceholder(icon: "rectangle.split.2x1", title: "选择一份基准素材",
                                               message: "从已盘点的文件中查找画面相近的版本。")
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
            }
        }.padding(22).frame(width: 850, height: 650)
            .task { await loadLibrary() }
            .task(id: selected?.id) { await loadPreview() }
            .onDisappear { scan?.cancel() }
    }

    private var chooser: some View {
        VStack(alignment: .leading, spacing: 7) {
            Text("基准素材").font(.headline)
            TextField("搜索文件名或路径", text: $query).textFieldStyle(.roundedBorder)
                .onChange(of: query) { _ in libraryLimit = 200 }
            if !loaded { ProgressView().controlSize(.small) }
            let subset = query.isEmpty ? library : library.filter { $0.id.localizedCaseInsensitiveContains(query) }
            if loaded && subset.isEmpty { Text("没有匹配的文件").foregroundStyle(.secondary).font(.callout) }
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 3) {
                    ForEach(subset.prefix(libraryLimit)) { file in
                        Button { choose(file) } label: {
                            VStack(alignment: .leading, spacing: 3) {
                                Text(file.name).font(.callout.weight(.medium))
                                Text(displayPath(file.folder)).font(.caption).foregroundStyle(.secondary)
                            }.lineLimit(1).truncationMode(.middle).padding(.horizontal, 8).padding(.vertical, 5)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(file.id == reference?.id ? lilac.opacity(0.14) : .clear,
                                            in: RoundedRectangle(cornerRadius: 6))
                        }.buttonStyle(.plain).help(displayPath(file.id)).accessibilityLabel(file.name)
                            .accessibilityAddTraits(file.id == reference?.id ? .isSelected : [])
                    }
                }
                if subset.count > libraryLimit { Button("显示更多素材") { libraryLimit += 200 } }
            }
        }
    }

    private func inspector(_ reference: ComparisonFile) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Toggle("包含其他已盘点目录", isOn: $includeOtherFolders).toggleStyle(.checkbox)
                    .onChange(of: includeOtherFolders) { _ in choose(reference) }
                Spacer(minLength: 5)
                if scan != nil {
                    ProgressView().controlSize(.small)
                    Button("停止") { scan?.cancel() }
                } else if checked < candidates.count || sourceSample == nil {
                    Button(checked == 0 ? "查找近似" : "继续比对") { analyze(reference) }
                        .buttonStyle(.borderedProminent).disabled(candidates.isEmpty)
                }
            }
            Text("已比对 \(checked.formatted()) / \(candidates.count.formatted()) 项 · \(matches.count.formatted()) 项近似")
                .font(.callout.monospacedDigit()).foregroundStyle(.secondary)
            if skipped > 0 {
                Text("其中 \(skipped.formatted()) 项因格式、大小或文件状态跳过。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if let failure { Text(failure).font(.callout).foregroundStyle(.secondary) }
            if candidates.isEmpty {
                Text("这个范围内没有其他可比对文件。内容完全相同的副本可在重复文件中审阅。")
                    .font(.callout).foregroundStyle(.secondary)
            } else if checked == candidates.count && matches.isEmpty {
                Text("未发现画面相近的文件。")
                    .font(.callout).foregroundStyle(.secondary)
            }
            if !matches.isEmpty {
                Picker("近似素材", selection: Binding<String?>(get: { selected?.id }, set: { id in
                    selected = matches.first { $0.id == id }
                })) {
                    ForEach(matches) { match in Text(match.file.name).tag(Optional(match.id)) }
                }.accessibilityLabel("选择近似素材")
            }
            HStack(alignment: .top, spacing: 9) {
                card(reference, title: "基准", sample: sourceSample, pending: scan != nil && sourceSample == nil)
                if let selected {
                    card(selected.file, title: "候选", sample: matchSample, pending: matchSample == nil && !previewError)
                }
            }
            if previewError { Text("候选文件已变化或无法预览。请重新盘点后再比对。").font(.callout).foregroundStyle(.secondary) }
            if group.id == "video", selected != nil {
                Picker("取样位置", selection: $frame) {
                    Text("20% 位置").tag(0)
                    Text("50% 位置").tag(1)
                    Text("80% 位置").tag(2)
                }.pickerStyle(.segmented)
            }
            Text(group.id == "video" ? "按三个画面取样点比对。结果仅供审阅。" : "按缩略图的画面结构与颜色比对。结果仅供审阅。")
                .font(.caption).foregroundStyle(.secondary)
        }
    }

    private func card(_ file: ComparisonFile, title: String, sample: MediaComparison.Sample?, pending: Bool) -> some View {
        Panel {
            HStack(spacing: 5) {
                Text(title).font(.caption.weight(.semibold)).foregroundStyle(lilac)
                if let role = file.role { Text("路径线索 · \(role)").font(.caption).foregroundStyle(.secondary) }
                Spacer(minLength: 1)
                FinderButton(path: file.id, reveal: true)
            }
            ZStack {
                RoundedRectangle(cornerRadius: 8).fill(.black.opacity(0.25))
                if let sample, let image = sample.frames[safe: frame] ?? sample.frames.first {
                    Image(decorative: image, scale: 1, orientation: .up).resizable().scaledToFit()
                } else if pending {
                    ProgressView().controlSize(.small)
                } else {
                    Image(systemName: group.id == "video" ? "film" : "photo").foregroundStyle(.secondary)
                }
            }.frame(height: 138).frame(maxWidth: .infinity).clipShape(RoundedRectangle(cornerRadius: 8))
            VStack(alignment: .leading, spacing: 4) {
                Text(file.name).font(.callout.weight(.semibold))
                Text(displayPath(file.folder)).font(.caption).foregroundStyle(.secondary)
                Text(bytes(file.input.stamp.bytes)).font(.caption).monospacedDigit()
            }.lineLimit(1).truncationMode(.middle).help(displayPath(file.id))
            if file.decision == "keep" || file.decision == "defer" {
                Text([verdicts[file.decision], file.reason].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · "))
                    .font(.caption).foregroundStyle(.secondary)
            }
            if !file.projects.isEmpty || !file.references.isEmpty {
                DisclosureGroup("\(file.projects.count) 个关联工程 · \(file.references.count) 处已知引用") {
                    VStack(alignment: .leading, spacing: 3) {
                        ForEach(file.projects + file.references, id: \.self) { path in
                            Text(displayPath(path)).font(.caption).textSelection(.enabled)
                        }
                    }.padding(.top, 5)
                }.font(.caption)
            } else {
                Text("暂无已索引引用").font(.caption).foregroundStyle(.secondary)
            }
        }.frame(maxWidth: .infinity, alignment: .topLeading)
    }

    private func loadLibrary() async {
        let entries = group.entries
        let worker = Task.detached(priority: .utility) {
            entries.compactMap(ComparisonFile.init).sorted { $0.id.localizedStandardCompare($1.id) == .orderedAscending }
        }
        library = await worker.value
        loaded = true
    }

    private func choose(_ file: ComparisonFile) {
        scan?.cancel()
        scan = nil
        generation = UUID()
        reference = file
        var seen: Set<[Int64]> = [[file.input.stamp.device, file.input.stamp.inode]]
        candidates = library.filter { candidate in
            (includeOtherFolders || file.folder == candidate.folder)
                && (file.duplicate.isEmpty || file.duplicate != candidate.duplicate)
                && seen.insert([candidate.input.stamp.device, candidate.input.stamp.inode]).inserted
        }
        matches = []
        selected = nil
        sourceSample = nil
        matchSample = nil
        failure = nil
        previewError = false
        frame = 1
        checked = 0
        skipped = 0
    }

    private func analyze(_ file: ComparisonFile) {
        let generation = self.generation
        let batch = Array(candidates.dropFirst(checked).prefix(group.id == "video" ? 24 : 100))
        let cached = sourceSample
        failure = nil
        scan = Task {
            defer { if self.generation == generation { scan = nil } }
            let worker = Task.detached(priority: .utility) {
                let source: MediaComparison.Sample
                if let cached {
                    try MediaComparison.check(file.input)
                    source = cached
                }
                else { source = try await MediaComparison.sample(file.input) }
                var found: [ComparisonMatch] = []
                var unavailable = 0
                for candidate in batch {
                    try Task.checkCancellation()
                    do {
                        let sample = try await MediaComparison.sample(candidate.input)
                        if let distance = MediaComparison.distance(source, sample) {
                            found.append(ComparisonMatch(file: candidate, distance: distance))
                        }
                    } catch is CancellationError { throw CancellationError() }
                    catch { unavailable += 1 }
                }
                try MediaComparison.check(file.input)
                return (source, found, unavailable)
            }
            do {
                let (source, found, unavailable) = try await withTaskCancellationHandler {
                    try await worker.value
                } onCancel: { worker.cancel() }
                guard self.generation == generation, !Task.isCancelled else { return }
                sourceSample = source
                checked += batch.count
                skipped += unavailable
                matches = (matches + found).sorted { lhs, rhs in
                    lhs.distance == rhs.distance ? lhs.id < rhs.id : lhs.distance < rhs.distance
                }
                if selected == nil { selected = matches.first }
            } catch {
                if self.generation == generation && !Task.isCancelled {
                    sourceSample = nil
                    matchSample = nil
                    selected = nil
                    matches = []
                    checked = 0
                    skipped = 0
                    failure = "无法读取基准素材。文件可能已经变化，或者超出当前支持的格式与大小。"
                }
            }
        }
    }

    private func loadPreview() async {
        matchSample = nil
        previewError = false
        guard let selected else { return }
        let worker = Task.detached(priority: .utility) { try await MediaComparison.sample(selected.file.input) }
        do {
            let sample = try await withTaskCancellationHandler { try await worker.value } onCancel: { worker.cancel() }
            if !Task.isCancelled { matchSample = sample }
        } catch {
            if !Task.isCancelled { previewError = true }
        }
    }
}

private extension Array {
    subscript(safe index: Index) -> Element? { indices.contains(index) ? self[index] : nil }
}
