import AVFoundation
import CoreGraphics
import Darwin
import Foundation
import ImageIO
import UniformTypeIdentifiers

enum MediaComparison {
    enum Kind: String, Sendable { case image, video }
    enum Failure: Error { case changed, unsupported }

    struct Stamp: Equatable, Sendable {
        let device: Int64
        let inode: Int64
        let bytes: Int64
        let modified: Int64
        let changed: Int64

        init(device: Int64, inode: Int64, bytes: Int64, modified: Int64, changed: Int64) {
            self.device = device
            self.inode = inode
            self.bytes = bytes
            self.modified = modified
            self.changed = changed
        }

        init(_ info: stat) {
            func nanos(_ time: timespec) -> Int64 { Int64(time.tv_sec) &* 1_000_000_000 &+ Int64(time.tv_nsec) }
            self.init(device: Int64(info.st_dev), inode: Int64(bitPattern: info.st_ino), bytes: info.st_size,
                      modified: nanos(info.st_mtimespec), changed: nanos(info.st_ctimespec))
        }
    }

    struct Input: Sendable {
        let path: String
        let kind: Kind
        let stamp: Stamp
    }

    struct Sample {
        let frames: [CGImage]
        let duration: Double?
        fileprivate let fingerprints: [Fingerprint]

        fileprivate init(frames: [CGImage], duration: Double?) throws {
            self.frames = frames
            self.duration = duration
            fingerprints = try frames.map(Fingerprint.init)
        }
    }

    static func sample(_ input: Input) async throws -> Sample {
        try Task.checkCancellation()
        let file = try PinnedFile(input)
        let result: Sample
        switch input.kind {
        case .image:
            result = try Sample(frames: [image(file)], duration: nil)
        case .video:
            result = try await video(file, path: input.path)
        }
        guard file.matches(input.stamp) else { throw Failure.changed }
        try check(input)
        return result
    }

    static func check(_ input: Input) throws { _ = try PinnedFile(input) }

    static func distance(_ a: Sample, _ b: Sample) -> Double? {
        switch (a.duration, b.duration) {
        case let (first?, second?):
            guard abs(first - second) <= max(0.3, min(first, second) * 0.05) else { return nil }
        case (nil, nil): break
        default: return nil
        }
        guard a.fingerprints.count == b.fingerprints.count, !a.fingerprints.isEmpty else { return nil }
        var total = 0.0
        for (first, second) in zip(a.fingerprints, b.fingerprints) {
            guard let match = first.distance(to: second) else { return nil }
            total += match
        }
        return total / Double(a.fingerprints.count)
    }

    private static func image(_ file: PinnedFile) throws -> CGImage {
        guard file.bytes <= 48 * 1024 * 1024 else { throw Failure.unsupported }
        var data = Data()
        while data.count < Int(file.bytes) {
            try Task.checkCancellation()
            data.append(try file.read(at: Int64(data.count), length: min(512 * 1024, Int(file.bytes) - data.count)))
        }
        guard let source = CGImageSourceCreateWithData(data as CFData, nil), CGImageSourceGetCount(source) == 1,
              let props = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any],
              let width = (props[kCGImagePropertyPixelWidth] as? NSNumber)?.intValue,
              let height = (props[kCGImagePropertyPixelHeight] as? NSNumber)?.intValue,
              (1...32_768).contains(width), (1...32_768).contains(height), width * height <= 100_000_000,
              let thumbnail = CGImageSourceCreateThumbnailAtIndex(source, 0, [
                kCGImageSourceCreateThumbnailFromImageAlways: true, kCGImageSourceCreateThumbnailWithTransform: true,
                kCGImageSourceThumbnailMaxPixelSize: 384, kCGImageSourceShouldCacheImmediately: true
              ] as CFDictionary) else { throw Failure.unsupported }
        return thumbnail
    }

    private static func video(_ file: PinnedFile, path: String) async throws -> Sample {
        let ext = URL(fileURLWithPath: path).pathExtension.lowercased()
        guard ["mov", "mp4", "m4v"].contains(ext), let type = UTType(filenameExtension: ext),
              let address = URL(string: "lumen-media://snapshot/asset.\(ext)") else { throw Failure.unsupported }
        let loader = VideoFileLoader(file: file, type: type.identifier)
        let asset = AVURLAsset(url: address, options: [AVURLAssetReferenceRestrictionsKey: AVAssetReferenceRestrictions.forbidAll.rawValue])
        asset.resourceLoader.setDelegate(loader, queue: loader.queue)
        let generator = AVAssetImageGenerator(asset: asset)
        generator.maximumSize = CGSize(width: 384, height: 384)
        generator.appliesPreferredTrackTransform = true
        let tolerance = CMTime(seconds: 0.06, preferredTimescale: 600)
        generator.requestedTimeToleranceBefore = tolerance
        generator.requestedTimeToleranceAfter = tolerance
        defer { withExtendedLifetime(loader) {} }
        return try await withTaskCancellationHandler {
            let duration = try await asset.load(.duration).seconds
            guard duration.isFinite, duration >= 0.5 else { throw Failure.unsupported }
            var frames: [CGImage] = []
            for portion in [0.2, 0.5, 0.8] {
                try Task.checkCancellation()
                let frame = try await generator.image(at: CMTime(seconds: duration * portion, preferredTimescale: 600))
                frames.append(frame.image)
            }
            return try Sample(frames: frames, duration: duration)
        } onCancel: {
            generator.cancelAllCGImageGeneration()
            asset.cancelLoading()
        }
    }
}

private final class PinnedFile {
    private let descriptor: Int32
    let bytes: Int64

    init(_ input: MediaComparison.Input) throws {
        guard input.path.hasPrefix("/"), input.stamp.bytes > 0 else { throw MediaComparison.Failure.changed }
        let components = input.path.split(separator: "/")
        guard let name = components.last, !components.contains(".."), !components.contains(".") else {
            throw MediaComparison.Failure.changed
        }
        let directoryFlags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC
        var parent = open("/", directoryFlags)
        guard parent >= 0 else { throw MediaComparison.Failure.changed }
        defer { close(parent) }
        for component in components.dropLast() {
            let next = openat(parent, String(component), directoryFlags)
            guard next >= 0 else { throw MediaComparison.Failure.changed }
            close(parent)
            parent = next
        }
        var info = stat()
        guard fstatat(parent, String(name), &info, AT_SYMLINK_NOFOLLOW) == 0,
              Self.matches(info, input.stamp) else { throw MediaComparison.Failure.changed }
        let file = openat(parent, String(name), O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        guard file >= 0 else { throw MediaComparison.Failure.changed }
        guard Self.matches(file, input.stamp) else {
            close(file)
            throw MediaComparison.Failure.changed
        }
        descriptor = file
        bytes = input.stamp.bytes
    }

    deinit { close(descriptor) }

    func matches(_ stamp: MediaComparison.Stamp) -> Bool { Self.matches(descriptor, stamp) }

    private static func matches(_ fd: Int32, _ stamp: MediaComparison.Stamp) -> Bool {
        var info = stat()
        return fstat(fd, &info) == 0 && matches(info, stamp)
    }

    private static func matches(_ info: stat, _ stamp: MediaComparison.Stamp) -> Bool {
        // Opening a cloud placeholder for data can start a download. Keep it outside comparison.
        (info.st_mode & S_IFMT) == S_IFREG && (info.st_flags & UInt32(SF_DATALESS)) == 0 && MediaComparison.Stamp(info) == stamp
    }

    func read(at offset: Int64, length: Int) throws -> Data {
        var buffer = Data(count: length)
        let count = buffer.withUnsafeMutableBytes { pread(descriptor, $0.baseAddress, length, offset) }
        guard count > 0 else { throw MediaComparison.Failure.changed }
        buffer.count = count
        return buffer
    }
}

private final class VideoFileLoader: NSObject, AVAssetResourceLoaderDelegate {
    let queue = DispatchQueue(label: "org.lumen.media-comparison.reader", qos: .utility)
    let file: PinnedFile
    let type: String
    private var remaining: Int64 = 128 * 1024 * 1024

    init(file: PinnedFile, type: String) {
        self.file = file
        self.type = type
    }

    func resourceLoader(_ resourceLoader: AVAssetResourceLoader,
                        shouldWaitForLoadingOfRequestedResource request: AVAssetResourceLoadingRequest) -> Bool {
        request.contentInformationRequest?.contentType = type
        request.contentInformationRequest?.contentLength = file.bytes
        request.contentInformationRequest?.isByteRangeAccessSupported = true
        if let data = request.dataRequest {
            let start = data.currentOffset
            guard (0...file.bytes).contains(start), data.requestedOffset >= 0,
                  data.requestedOffset <= start, data.requestedLength >= 0 else {
                request.finishLoading(with: MediaComparison.Failure.unsupported)
                return true
            }
            var offset = start
            let end = data.requestsAllDataToEndOfResource ? file.bytes
                : data.requestedOffset + min(Int64(data.requestedLength), file.bytes - data.requestedOffset)
            do {
                guard end - offset <= remaining else { throw MediaComparison.Failure.unsupported }
                while offset < end && !request.isCancelled {
                    let chunk = try file.read(at: offset, length: Int(min(512 * 1024, end - offset)))
                    data.respond(with: chunk)
                    offset += Int64(chunk.count)
                    remaining -= Int64(chunk.count)
                }
            } catch {
                request.finishLoading(with: error)
                return true
            }
        }
        if !request.isCancelled { request.finishLoading() }
        return true
    }
}

private struct Fingerprint {
    private let horizontal: UInt64
    private let vertical: UInt64
    private let color: [Int]
    private let contrast: Int
    private let aspect: Double

    init(_ image: CGImage) throws {
        var grid = [UInt8](repeating: 0, count: 9 * 9 * 4)
        let rendered = grid.withUnsafeMutableBytes { pixels -> Bool in
            guard let canvas = CGContext(data: pixels.baseAddress, width: 9, height: 9, bitsPerComponent: 8,
                                         bytesPerRow: 36, space: CGColorSpaceCreateDeviceRGB(),
                                         bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else { return false }
            canvas.interpolationQuality = .high
            canvas.draw(image, in: CGRect(x: 0, y: 0, width: 9, height: 9))
            return true
        }
        guard rendered else { throw MediaComparison.Failure.unsupported }
        let channels = grid.enumerated().compactMap { $0.offset % 4 == 3 ? nil : Int($0.element) }
        color = channels
        let lightness = stride(from: 0, to: channels.count, by: 3).map { i -> Int in
            let red = channels[i] * 3
            let green = channels[i + 1] * 6
            return (red + green + channels[i + 2]) / 10
        }
        contrast = (lightness.max() ?? 0) - (lightness.min() ?? 0)
        aspect = Double(image.width) / Double(image.height)
        var across: UInt64 = 0, down: UInt64 = 0
        for y in 0..<8 {
            for x in 0..<8 {
                let i = y * 9 + x, bit = UInt64(1) << (y * 8 + x)
                if lightness[i] > lightness[i + 1] + 3 { across |= bit }
                if lightness[i] > lightness[i + 9] + 3 { down |= bit }
            }
        }
        horizontal = across
        vertical = down
    }

    func distance(to other: Fingerprint) -> Double? {
        guard contrast >= 12, other.contrast >= 12, abs(log(aspect / other.aspect)) <= 0.08 else { return nil }
        let differences = (horizontal ^ other.horizontal).nonzeroBitCount + (vertical ^ other.vertical).nonzeroBitCount
        let colorError = Double(zip(color, other.color).reduce(0) { $0 + abs($1.0 - $1.1) }) / Double(color.count)
        guard differences <= 20, colorError <= 24 else { return nil }
        return Double(differences) / 128 + colorError / 255
    }
}
