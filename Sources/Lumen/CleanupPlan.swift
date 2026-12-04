import Foundation

struct CleanupFootprint {
    private(set) var logical: Int64 = 0
    private(set) var allocated: Int64 = 0
    private(set) var estimatedReclaimable: Int64 = 0
    private(set) var hasReclaimEstimate = true

    init(_ entries: [Entry]) {
        var identities = Set<FileIdentity>()
        var unverifiedPaths = Set<String>()
        for entry in entries {
            logical += entry.size
            let identity = FileIdentity(entry)
            let hasIdentity = entry.raw["dev"] != nil && identity.inode != 0
            let first = hasIdentity ? identities.insert(identity).inserted : unverifiedPaths.insert(entry.path).inserted
            let links = entry.raw.number("nlink")
            let verified = hasIdentity && links > 0 && entry.raw["allocated_bytes"] != nil
            hasReclaimEstimate = hasReclaimEstimate && verified
            guard first else { continue }
            allocated += entry.allocated
            if verified && links == 1 && entry.raw.string("kind") != "symlink"
                && entry.raw.paths("refs").isEmpty && entry.raw.paths("shared_owners").isEmpty
                && entry.raw.paths("projects").count <= 1 && entry.raw["shared_container"] as? Bool != true {
                estimatedReclaimable += entry.allocated
            }
        }
    }
}

struct CleanupPlan {
    struct Key: Hashable {
        let family: Family
        let decision: String
    }

    enum Family: Hashable {
        case developer(String), application(String), project([String])
        case leftovers, duplicates, downloads, caches, logs, other

        init(_ entry: Entry) {
            let raw = entry.raw
            let tool = raw.string("developer_cache")
            let projects = raw.paths("projects")
            if raw["residual"] as? Bool == true { self = .leftovers }
            else if !tool.isEmpty { self = .developer(tool) }
            else if !projects.isEmpty { self = .project(projects.sorted()) }
            else if !raw.string("cleanup_kind").isEmpty && !entry.owner.isEmpty { self = .application(entry.owner) }
            else if !raw.string("duplicate_group").isEmpty { self = .duplicates }
            else if entry.path.split(separator: "/").contains("Downloads") { self = .downloads }
            else if raw.string("kind") == "cache" { self = .caches }
            else if raw.string("kind") == "log" { self = .logs }
            else { self = .other }
        }

        var title: String {
            switch self {
            case .developer(let name): return "\(name) 开发缓存"
            case .application(let name): return "\(name) 应用数据"
            case .project(let paths):
                return paths.count == 1 ? URL(fileURLWithPath: paths[0]).lastPathComponent + " 工程产物" : "跨工程候选"
            case .leftovers: return "卸载残留"
            case .duplicates: return "重复文件"
            case .downloads: return "下载文件"
            case .caches: return "缓存文件"
            case .logs: return "日志文件"
            case .other: return "其他待审阅文件"
            }
        }
    }

    struct Group: Identifiable {
        let id: Key
        let paths: [String]
        let footprint: CleanupFootprint
        let reasons: [String]
        var title: String { id.family.title }

        init(key: Key, entries: [Entry]) {
            id = key
            paths = entries.map(\.path)
            footprint = CleanupFootprint(entries)
            var counts: [String: Int] = [:]
            for entry in entries where !entry.reason.isEmpty { counts[entry.reason, default: 0] += 1 }
            reasons = counts.keys.sorted { a, b in
                let lhs = counts[a] ?? 0, rhs = counts[b] ?? 0
                return lhs == rhs ? a < b : lhs > rhs
            }.prefix(2).map { $0 }
        }
    }

    let groups: [Group]
    let footprint: CleanupFootprint

    init(entries: [Entry]) {
        let candidates = entries.filter { ["safe", "review"].contains($0.decision) }
        footprint = CleanupFootprint(candidates)
        groups = Dictionary(grouping: candidates) { Key(family: Family($0), decision: $0.decision) }
            .map { Group(key: $0.key, entries: $0.value) }
            .sorted {
                if $0.footprint.allocated != $1.footprint.allocated { return $0.footprint.allocated > $1.footprint.allocated }
                if $0.id.decision != $1.id.decision { return $0.id.decision == "safe" }
                if $0.title != $1.title { return $0.title.localizedStandardCompare($1.title) == .orderedAscending }
                return ($0.paths.first ?? "") < ($1.paths.first ?? "")
            }
    }
}
