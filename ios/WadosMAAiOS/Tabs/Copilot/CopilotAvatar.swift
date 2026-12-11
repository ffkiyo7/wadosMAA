//
//  CopilotAvatar.swift
//  Wado's MAA (iOS)
//
//  干员头像（三级缓存：内存 → 磁盘 → 官服资源 CDN）、三态样式（正常 / 练度不足 / 未拥有）、
//  单行截断/多行流式排布，以及关卡六边形通关图标（v5 原型）。
//

import CryptoKit
import SwiftUI
import UIKit
import WadosMAAShared

// MARK: - 干员头像缓存

@MainActor
final class OperatorAvatarMemoryCache {
    static let shared = OperatorAvatarMemoryCache()
    private let cache: NSCache<NSString, UIImage> = {
        let cache = NSCache<NSString, UIImage>()
        cache.countLimit = 256
        return cache
    }()

    func image(for key: String) -> UIImage? {
        cache.object(forKey: key as NSString)
    }

    func store(_ image: UIImage, for key: String) {
        cache.setObject(image, forKey: key as NSString)
    }
}

actor OperatorAvatarLoader {
    static let shared = OperatorAvatarLoader()

    private static let cdnBase = "https://web.hycdn.cn/arknights/game/assets/char_skin/avatar/"
    private var inFlight: [String: Task<UIImage?, Never>] = [:]
    private let session: URLSession = {
        let config = URLSessionConfiguration.default
        config.timeoutIntervalForRequest = 12
        config.timeoutIntervalForResource = 20
        return URLSession(configuration: config)
    }()

    private lazy var cacheDirectory: URL? = {
        guard let caches = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first else {
            return nil
        }
        let dir = caches.appending(path: "OperatorAvatars", directoryHint: .isDirectory)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }()

    nonisolated static func cacheKey(for op: CopilotOperator) -> String {
        if !op.skinId.isEmpty { return op.skinId }
        if !op.charId.isEmpty { return "\(op.charId)#1" }
        return op.name
    }

    nonisolated static func candidateURLs(for op: CopilotOperator) -> [URL] {
        var names: [String] = []
        if !op.skinId.isEmpty { names.append(op.skinId) }
        if !op.charId.isEmpty {
            let fallback = "\(op.charId)#1"
            if !names.contains(fallback) { names.append(fallback) }
        }
        return names.compactMap(avatarURL(for:))
    }

    private nonisolated static func avatarURL(for assetName: String) -> URL? {
        let allowed = CharacterSet.urlPathAllowed.subtracting(CharacterSet(charactersIn: "#?/"))
        guard let encoded = assetName.addingPercentEncoding(withAllowedCharacters: allowed) else { return nil }
        return URL(string: "\(cdnBase)\(encoded).png")
    }

    func load(_ op: CopilotOperator) async -> UIImage? {
        let key = Self.cacheKey(for: op)
        if let existing = inFlight[key] {
            return await existing.value
        }
        let urls = Self.candidateURLs(for: op)
        guard !urls.isEmpty else { return nil }

        let task = Task<UIImage?, Never> {
            if let disk = self.readDisk(for: key) {
                await MainActor.run { OperatorAvatarMemoryCache.shared.store(disk, for: key) }
                return disk
            }
            for url in urls {
                if let (data, image) = await self.fetch(url) {
                    self.writeDisk(data, for: key)
                    await MainActor.run { OperatorAvatarMemoryCache.shared.store(image, for: key) }
                    return image
                }
            }
            return nil
        }
        inFlight[key] = task
        let result = await task.value
        inFlight[key] = nil
        return result
    }

    private func fetch(_ url: URL) async -> (Data, UIImage)? {
        do {
            let (data, response) = try await session.data(from: url)
            guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode),
                let image = UIImage(data: data)
            else { return nil }
            return (data, image)
        } catch {
            return nil
        }
    }

    private func fileURL(for key: String) -> URL? {
        guard let dir = cacheDirectory else { return nil }
        let digest = SHA256.hash(data: Data(key.utf8)).map { String(format: "%02x", $0) }.joined()
        return dir.appending(path: "\(digest).png", directoryHint: .notDirectory)
    }

    private func readDisk(for key: String) -> UIImage? {
        guard let url = fileURL(for: key), let data = try? Data(contentsOf: url) else { return nil }
        return UIImage(data: data)
    }

    private func writeDisk(_ data: Data, for key: String) {
        guard let url = fileURL(for: key) else { return }
        try? data.write(to: url, options: .atomic)
    }
}

// MARK: - 单个干员头像（v5 .av / .is-gap / .is-miss）

struct OperatorAvatarView: View {
    let op: CopilotOperator
    @State private var image: UIImage?

    private static let size: CGFloat = 40
    private static let radius: CGFloat = 10

    private var cacheKey: String { OperatorAvatarLoader.cacheKey(for: op) }

    init(op: CopilotOperator) {
        self.op = op
        let key = OperatorAvatarLoader.cacheKey(for: op)
        _image = State(initialValue: OperatorAvatarMemoryCache.shared.image(for: key))
    }

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: Self.radius, style: .continuous)
        ZStack {
            if !op.isMissing {
                shape.fill(Palette.raised)
            }
            avatarContent
                .clipShape(shape)
            if op.isGap {
                shape.fill(Color(red: 201 / 255, green: 42 / 255, blue: 34 / 255).opacity(0.28))
            }
            borderOverlay(shape)
        }
        .frame(width: Self.size, height: Self.size)
        .task(id: cacheKey) {
            if let cached = OperatorAvatarMemoryCache.shared.image(for: cacheKey) {
                image = cached
                return
            }
            let loaded = await OperatorAvatarLoader.shared.load(op)
            if !Task.isCancelled { image = loaded }
        }
        .accessibilityLabel(accessibilityText)
    }

    @ViewBuilder private var avatarContent: some View {
        if let image {
            Image(uiImage: image)
                .resizable()
                .scaledToFill()
                .frame(width: Self.size, height: Self.size)
                .saturation(op.isMissing ? 0 : 1)
                .opacity(op.isMissing ? 0.28 : 1)
        } else {
            Text(String(op.name.prefix(2)))
                .font(.system(size: 11, weight: .semibold))
                .foregroundStyle(Palette.secondary)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
                .padding(.horizontal, 2)
                .opacity(op.isMissing ? 0.45 : 1)
        }
    }

    @ViewBuilder private func borderOverlay(_ shape: RoundedRectangle) -> some View {
        if op.isMissing {
            shape.strokeBorder(
                Palette.red.opacity(0.82),
                style: StrokeStyle(lineWidth: 1.5, dash: [4, 3]))
        } else if op.isGap {
            shape.strokeBorder(Palette.red, lineWidth: 1.5)
        } else {
            shape.strokeBorder(Palette.avatarRing, lineWidth: 0.75)
        }
    }

    private var accessibilityText: String {
        if op.isMissing { return "\(op.name)，未拥有" }
        if op.isGap { return op.gap.isEmpty ? "\(op.name)，练度不足" : "\(op.name)，\(op.gap)" }
        return op.name
    }
}

// MARK: - 头像排布（收起单行 +N / 展开多行流式）

struct OperatorAvatarStrip: View {
    let operators: [CopilotOperator]
    let expanded: Bool

    private static let collapsedLimit = 6

    var body: some View {
        if expanded {
            AvatarFlowLayout(horizontalSpacing: 7, verticalSpacing: 9) {
                ForEach(operators) { op in
                    OperatorAvatarView(op: op)
                }
            }
        } else {
            let overflow = max(0, operators.count - Self.collapsedLimit)
            let visible = overflow > 0 ? Array(operators.prefix(Self.collapsedLimit)) : operators
            HStack(spacing: 7) {
                ForEach(visible) { op in
                    OperatorAvatarView(op: op)
                }
                if overflow > 0 {
                    Text("+\(overflow)")
                        .appFont(.caption, weight: .semibold)
                        .monospacedDigit()
                        .lineLimit(1)
                        .minimumScaleFactor(0.75)
                        .foregroundStyle(Palette.secondary)
                        .frame(width: 40, height: 40)
                        .background(Palette.raised, in: .rect(cornerRadius: 10, style: .continuous))
                        .accessibilityLabel("还有 \(overflow) 名干员")
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

/// 展开态多行流式排布，避免 GeometryReader 撑塌卡片高度。
struct AvatarFlowLayout: Layout {
    var horizontalSpacing: CGFloat = 7
    var verticalSpacing: CGFloat = 9

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let maxWidth = proposal.width ?? .infinity
        var x: CGFloat = 0
        var y: CGFloat = 0
        var lineHeight: CGFloat = 0
        var usedWidth: CGFloat = 0

        for subview in subviews {
            let size = subview.sizeThatFits(.unspecified)
            if x > 0, x + size.width > maxWidth {
                x = 0
                y += lineHeight + verticalSpacing
                lineHeight = 0
            }
            usedWidth = max(usedWidth, x + size.width)
            x += size.width + horizontalSpacing
            lineHeight = max(lineHeight, size.height)
        }
        return CGSize(width: proposal.width ?? usedWidth, height: y + lineHeight)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        var x = bounds.minX
        var y = bounds.minY
        var lineHeight: CGFloat = 0

        for subview in subviews {
            let size = subview.sizeThatFits(.unspecified)
            if x > bounds.minX, x + size.width > bounds.maxX + 0.5 {
                x = bounds.minX
                y += lineHeight + verticalSpacing
                lineHeight = 0
            }
            subview.place(at: CGPoint(x: x, y: y), proposal: ProposedViewSize(size))
            x += size.width + horizontalSpacing
            lineHeight = max(lineHeight, size.height)
        }
    }
}

// MARK: - 关卡六边形通关图标（v5 #hex-none / #hex-normal / #hex-full）
// 红标 = 普通已通（含没有突袭的关），白标 = 突袭也通了；跟游戏里一致。

enum StageClearBadgeState: Equatable {
    case none
    case normal
    case full

    init(clearState: String) {
        switch clearState {
        case "full": self = .full
        case "normal": self = .normal
        default: self = .none
        }
    }
}

struct StageHexIcon: View {
    let state: StageClearBadgeState

    var body: some View {
        Canvas { context, size in
            let scale = min(size.width, size.height) / 18.0
            func pt(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
                CGPoint(x: x * scale, y: y * scale)
            }
            func polygon(_ points: [(CGFloat, CGFloat)]) -> Path {
                var path = Path()
                guard let first = points.first else { return path }
                path.move(to: pt(first.0, first.1))
                for point in points.dropFirst() {
                    path.addLine(to: pt(point.0, point.1))
                }
                path.closeSubpath()
                return path
            }

            switch state {
            case .none:
                let hex = polygon([(9, 1.4), (15.6, 5.2), (15.6, 12.8), (9, 16.6), (2.4, 12.8), (2.4, 5.2)])
                context.stroke(
                    hex, with: .color(Palette.hexOff),
                    style: StrokeStyle(lineWidth: 1.5 * scale, lineJoin: .round))

            case .normal:
                let hex = polygon([(9, 1.4), (15.6, 5.2), (15.6, 12.8), (9, 16.6), (2.4, 12.8), (2.4, 5.2)])
                context.fill(hex, with: .color(Palette.redSoft))
                context.stroke(
                    hex, with: .color(Palette.red),
                    style: StrokeStyle(lineWidth: 1.35 * scale, lineJoin: .round))
                let diamonds: [[(CGFloat, CGFloat)]] = [
                    [(9, 4.7), (10.3, 6.2), (9, 7.7), (7.7, 6.2)],
                    [(6.3, 9.2), (7.6, 10.7), (6.3, 12.2), (5.0, 10.7)],
                    [(11.7, 9.2), (13.0, 10.7), (11.7, 12.2), (10.4, 10.7)],
                ]
                for diamond in diamonds {
                    context.fill(polygon(diamond), with: .color(Palette.red))
                }

            case .full:
                let hex = polygon([(9, 1.1), (15.9, 5.0), (15.9, 13.0), (9, 16.9), (2.1, 13.0), (2.1, 5.0)])
                context.fill(hex, with: .color(Palette.hexFullBackground))
                let diamonds: [[(CGFloat, CGFloat)]] = [
                    [(9, 4.6), (10.35, 6.15), (9, 7.7), (7.65, 6.15)],
                    [(6.25, 9.15), (7.6, 10.7), (6.25, 12.25), (4.9, 10.7)],
                    [(11.75, 9.15), (13.1, 10.7), (11.75, 12.25), (10.4, 10.7)],
                ]
                for diamond in diamonds {
                    context.fill(polygon(diamond), with: .color(.white))
                }
            }
        }
        .frame(width: 15, height: 15)
        .accessibilityHidden(true)
    }
}
