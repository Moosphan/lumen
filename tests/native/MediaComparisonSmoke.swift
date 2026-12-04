import AVFoundation
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

@main struct MediaComparisonSmoke {
    static func main() async throws {
        guard let directory = ProcessInfo.processInfo.environment["LUMEN_MEDIA_FIXTURE"],
              directory == ProcessInfo.processInfo.environment["TMPDIR"] else {
            fatalError("Run only with a dedicated temporary fixture directory")
        }
        var canonical = [CChar](repeating: 0, count: Int(PATH_MAX))
        guard realpath(directory, &canonical) != nil else { throw CocoaError(.fileNoSuchFile) }
        let lab = URL(fileURLWithPath: String(cString: canonical), isDirectory: true)
        let origin = lab.appendingPathComponent("source.png")
        let proxy = lab.appendingPathComponent("proxy.jpg")
        let other = lab.appendingPathComponent("unrelated.png")
        writeImage(origin, size: 320, type: .png)
        writeImage(proxy, size: 120, type: .jpeg)
        writeImage(other, size: 320, type: .png, inverse: true)

        let anchor = try fixture(origin, kind: .image)
        let image = try await MediaComparison.sample(anchor)
        let resized = try await MediaComparison.sample(fixture(proxy, kind: .image))
        let different = try await MediaComparison.sample(fixture(other, kind: .image))
        precondition(MediaComparison.distance(image, resized) != nil)
        precondition(MediaComparison.distance(image, different) == nil)

        let stale = try fixture(proxy, kind: .image)
        try FileManager.default.removeItem(at: proxy)
        try FileManager.default.createSymbolicLink(at: proxy, withDestinationURL: origin)
        do {
            _ = try await MediaComparison.sample(stale)
            fatalError("A replaced path must be rejected")
        } catch MediaComparison.Failure.changed { }

        let master = lab.appendingPathComponent("master.mov")
        let deliverable = lab.appendingPathComponent("export.mov")
        let unrelated = lab.appendingPathComponent("unrelated.mov")
        try await writeVideo(master, size: 160, codec: .jpeg)
        try await writeVideo(deliverable, size: 96, codec: .h264)
        try await writeVideo(unrelated, size: 96, codec: .h264, inverse: true)
        let video = try await MediaComparison.sample(fixture(master, kind: .video))
        let transcode = try await MediaComparison.sample(fixture(deliverable, kind: .video))
        let otherFilm = try await MediaComparison.sample(fixture(unrelated, kind: .video))
        precondition(video.frames.count == 3 && transcode.frames.count == 3)
        precondition(MediaComparison.distance(video, transcode) != nil)
        precondition(MediaComparison.distance(video, otherFilm) == nil)
        print("Media comparison verified resized/re-encoded images, three sampled frames from JPEG and H.264 videos, unrelated scenes, and link replacement rejection.")
    }

    private static func fixture(_ url: URL, kind: MediaComparison.Kind) throws -> MediaComparison.Input {
        var st = stat()
        guard lstat(url.path, &st) == 0 else { throw CocoaError(.fileNoSuchFile) }
        return MediaComparison.Input(path: url.path, kind: kind, stamp: MediaComparison.Stamp(st))
    }

    private static func paint(_ canvas: CGContext, size: Int, inverse: Bool = false, phase: Int = 0) {
        let width = CGFloat(size)
        canvas.setFillColor(red: inverse ? 0.92 : 0.07, green: inverse ? 0.75 : 0.19, blue: 0.21, alpha: 1)
        canvas.fill(CGRect(x: 0, y: 0, width: width, height: width))
        canvas.setFillColor(red: inverse ? 0.07 : 0.91, green: 0.58, blue: inverse ? 0.91 : 0.22, alpha: 1)
        canvas.fillEllipse(in: CGRect(x: width * (0.12 + 0.07 * Double(phase)), y: width * 0.52,
                                      width: width * 0.36, height: width * 0.36))
        canvas.setFillColor(red: 0.27, green: 0.35, blue: 0.89, alpha: 1)
        canvas.fill(CGRect(x: width * 0.59, y: width * 0.14, width: width * 0.19, height: width * 0.53))
    }

    private static func writeImage(_ url: URL, size: Int, type: UTType, inverse: Bool = false) {
        let canvas = CGContext(data: nil, width: size, height: size, bitsPerComponent: 8, bytesPerRow: size * 4,
                               space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)!
        paint(canvas, size: size, inverse: inverse)
        let file = CGImageDestinationCreateWithURL(url as CFURL, type.identifier as CFString, 1, nil)!
        CGImageDestinationAddImage(file, canvas.makeImage()!, [kCGImageDestinationLossyCompressionQuality: 0.73] as CFDictionary)
        precondition(CGImageDestinationFinalize(file))
    }

    private static func writeVideo(_ url: URL, size: Int, codec: AVVideoCodecType, inverse: Bool = false) async throws {
        let writer = try AVAssetWriter(outputURL: url, fileType: .mov)
        let input = AVAssetWriterInput(mediaType: .video, outputSettings: [AVVideoCodecKey: codec,
                                       AVVideoWidthKey: size, AVVideoHeightKey: size])
        input.expectsMediaDataInRealTime = false
        let adapter = AVAssetWriterInputPixelBufferAdaptor(assetWriterInput: input,
            sourcePixelBufferAttributes: [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
                                          kCVPixelBufferWidthKey as String: size, kCVPixelBufferHeightKey as String: size])
        writer.add(input)
        guard writer.startWriting() else { throw writer.error ?? CocoaError(.fileWriteUnknown) }
        writer.startSession(atSourceTime: .zero)
        for frame in 0..<24 {
            for _ in 0..<250 where !input.isReadyForMoreMediaData {
                try await Task.sleep(for: .milliseconds(8))
            }
            guard input.isReadyForMoreMediaData, let pool = adapter.pixelBufferPool else {
                throw writer.error ?? CocoaError(.fileWriteUnknown)
            }
            var buffer: CVPixelBuffer?
            precondition(CVPixelBufferPoolCreatePixelBuffer(nil, pool, &buffer) == kCVReturnSuccess)
            guard let buffer else { throw CocoaError(.fileWriteUnknown) }
            CVPixelBufferLockBaseAddress(buffer, [])
            let canvas = CGContext(data: CVPixelBufferGetBaseAddress(buffer), width: size, height: size,
                                   bitsPerComponent: 8, bytesPerRow: CVPixelBufferGetBytesPerRow(buffer),
                                   space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGBitmapInfo.byteOrder32Little.rawValue |
                                    CGImageAlphaInfo.noneSkipFirst.rawValue)!
            paint(canvas, size: size, inverse: inverse, phase: frame / 8)
            CVPixelBufferUnlockBaseAddress(buffer, [])
            guard adapter.append(buffer, withPresentationTime: CMTime(value: Int64(frame), timescale: 12)) else {
                throw writer.error ?? CocoaError(.fileWriteUnknown)
            }
        }
        input.markAsFinished()
        await writer.finishWriting()
        if let error = writer.error { throw error }
    }
}
