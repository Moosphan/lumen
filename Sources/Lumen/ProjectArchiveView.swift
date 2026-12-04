import AppKit
import SwiftUI

struct ProjectArchiveView: View {
    @ObservedObject var store: Store
    let project: WorkspaceProject
    @Environment(\.dismiss) private var dismiss
    @State private var target: URL?
    @State private var plan: Object?
    @State private var confirmedScan = ""
    @State private var result: Object?
    @State private var status: String?
    @State private var attempted = false

    private var busy: Bool { ["project_archive_preview", "project_archive"].contains(store.busy) }

    var body: some View {
        VStack(alignment: .leading, spacing: 13) {
            Label("工程归档", systemImage: "externaldrive.badge.plus").font(.title2.bold())
            Text(project.detail.title).font(.headline)
            Text(displayPath(project.id)).font(.callout).foregroundStyle(.secondary).textSelection(.enabled)
            ScrollView {
                VStack(alignment: .leading, spacing: 13) {
                    if let result { completed(result) }
                    else {
                        targetPanel
                        if let plan { previewPanel(plan) }
                        if let status { Label(status, systemImage: "info.circle").font(.callout).foregroundStyle(.secondary) }
                        if attempted, let message = store.projectArchiveError {
                            Label(message, systemImage: "exclamationmark.circle").font(.callout).foregroundStyle(.orange)
                                .textSelection(.enabled)
                        }
                    }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }.frame(minHeight: 235, maxHeight: 420)
            Divider()
            HStack {
                if busy {
                    ProgressView(store.busy == "project_archive" ? "正在复制并校验工程…" : "正在生成归档预览…")
                        .controlSize(.small).font(.callout)
                    Spacer()
                    Button("停止") { store.cancelProjectArchive() }
                } else {
                    Spacer()
                    Button("完成") { dismiss() }.keyboardShortcut(.cancelAction)
                    if result == nil, let plan, store.projectArchiveError == nil {
                        Button("创建归档副本") { createArchive(plan) }.buttonStyle(.borderedProminent)
                            .disabled(confirmedScan != store.data.string("scan_id") || !store.busy.isEmpty)
                    }
                }
            }
        }.padding(24).frame(width: 565)
            .interactiveDismissDisabled(busy)
    }

    private var targetPanel: some View {
        Panel {
            HStack(spacing: 10) {
                VStack(alignment: .leading, spacing: 4) {
                    Text("归档位置").font(.headline)
                    if let target {
                        Text(displayPath(target.path)).font(.callout).foregroundStyle(.secondary)
                            .lineLimit(2).truncationMode(.middle).help(target.path)
                    } else {
                        Text("选择已挂载外置磁盘上的目标文件夹。")
                            .font(.callout).foregroundStyle(.secondary)
                    }
                }
                Spacer(minLength: 5)
                Button(target == nil ? "选择目录…" : "更换目录…", action: chooseDestination)
                    .disabled(!store.busy.isEmpty)
            }
            if target != nil && (plan == nil || store.projectArchiveError != nil) {
                Button("预览归档范围", action: preview).disabled(!store.busy.isEmpty)
            }
        }
    }

    private func previewPanel(_ plan: Object) -> some View {
        Panel {
            Text("即将复制").font(.headline)
            Text("\(plan.number("files").formatted()) 个文件 · \(bytes(plan.number("bytes"))) · \(plan.number("links").formatted()) 个相对链接")
                .font(.callout.monospacedDigit())
            Text(displayPath(plan.string("archive"))).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
            exclusions(plan)
            Text("副本通过内容与已识别路径引用校验后才会发布。原工程保留在原位置。")
                .font(.callout).foregroundStyle(.secondary)
        }
    }

    private func completed(_ result: Object) -> some View {
        Panel {
            Label("归档副本已校验", systemImage: "checkmark.circle.fill").font(.headline).foregroundStyle(lilac)
            Text("\(result.number("files").formatted()) 个文件 · \(result.number("references").formatted()) 处已核对引用")
                .font(.callout.monospacedDigit())
            Text(displayPath(result.string("archive"))).font(.callout).textSelection(.enabled)
            FinderButton(path: result.string("archive"), reveal: true)
            exclusions(result)
            let warnings = result.paths("warnings")
            if !warnings.isEmpty {
                DisclosureGroup("未解析的引用线索（\(result.number("warning_count").formatted())）") {
                    ForEach(warnings, id: \.self) { warning in
                        Text(warning).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                    }
                }.font(.callout)
            }
        }
    }

    @ViewBuilder private func exclusions(_ report: Object) -> some View {
        if report.number("omitted_count") > 0 {
            DisclosureGroup("已按扫描设置排除（\(report.number("omitted_count").formatted())）") {
                ForEach(report.paths("omitted"), id: \.self) { name in
                    Text(name).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                }
            }.font(.callout)
        }
    }

    private func chooseDestination() {
        let chooser = NSOpenPanel()
        chooser.title = "选择外置卷上的归档位置"
        chooser.directoryURL = URL(fileURLWithPath: "/Volumes", isDirectory: true)
        chooser.canChooseFiles = false
        chooser.canChooseDirectories = true
        chooser.allowsMultipleSelection = false
        guard chooser.runModal() == .OK, let directory = chooser.url else { return }
        plan = nil
        target = nil
        attempted = false
        let volume = try? directory.resourceValues(forKeys: [.volumeIsLocalKey, .volumeIsInternalKey, .volumeIsReadOnlyKey])
        guard volume?.volumeIsLocal == true, volume?.volumeIsInternal == false, volume?.volumeIsReadOnly == false else {
            status = "请选择可写的本地外置磁盘。"
            return
        }
        target = directory
        preview()
    }

    private func preview() {
        guard let target, store.busy.isEmpty else { return }
        status = nil
        attempted = true
        plan = nil
        let scan = store.data.string("scan_id")
        store.call("project_archive_preview", ["project": project.id, "destination": target.path, "scan_id": scan]) { payload in
            if payload.string("status") == "cancelled" { status = "已停止生成预览。" }
            else { plan = payload; confirmedScan = scan }
        }
    }

    private func createArchive(_ plan: Object) {
        status = nil
        store.call("project_archive", ["preview_id": plan.string("preview_id"), "scan_id": confirmedScan]) { payload in
            if payload.string("status") == "cancelled" { status = "归档已停止，原工程仍在原位置。" }
            else { result = payload }
        }
    }
}
