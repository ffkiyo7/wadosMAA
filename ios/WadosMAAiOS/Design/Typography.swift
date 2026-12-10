//
//  Typography.swift
//  Wado's MAA (iOS)
//
//  全端语义字号 Token：默认字号保持设计稿阶梯，跟随系统「更大字体」缩放；大数字封顶，避免挤破卡片。
//

import SwiftUI

enum AppTextStyle {
    /// 首页焦点场次超大时间（42 pt heavy，封顶 1.5×）。
    case hero
    /// 页面主标题与核心大读数（30 pt heavy，封顶 1.5×）。
    case display
    /// 数据格主值与重点数字（21 pt bold）。
    case metric
    /// 主操作 CTA 按钮与强调型卡片标题（17 pt bold）。
    case headline
    /// 一级页常规列表行与正文（16 pt regular）。
    case body
    /// 卡片分组小标题、胶囊控件、Banner / Toast 与卡片说明正文（15 pt semibold）。
    case subhead
    /// 常规业务文字下限：标签、元信息、分区胶囊、关卡格与作者（14 pt regular）。
    case caption
    /// 原始运行日志等宽文字（13 pt monospaced）。
    case mono
    /// 列表与卡片指示箭头（12 pt bold）。
    case chevron

    var size: CGFloat {
        switch self {
        case .hero: 42
        case .display: 30
        case .metric: 21
        case .headline: 17
        case .body: 16
        case .subhead: 15
        case .caption: 14
        case .mono: 13
        case .chevron: 12
        }
    }

    var defaultWeight: Font.Weight {
        switch self {
        case .hero, .display: .heavy
        case .metric, .headline, .chevron: .bold
        case .subhead: .semibold
        case .body, .caption, .mono: .regular
        }
    }

    var relativeTextStyle: Font.TextStyle {
        switch self {
        case .hero: .largeTitle
        case .display: .title
        case .metric: .title3
        case .headline: .headline
        case .body: .callout
        case .subhead: .subheadline
        case .caption, .mono: .footnote
        case .chevron: .caption
        }
    }

    var design: Font.Design? {
        self == .mono ? .monospaced : nil
    }

    var maxScale: CGFloat {
        switch self {
        case .hero, .display: 1.5
        default: .infinity
        }
    }
}

extension View {
    func appFont(_ style: AppTextStyle, weight: Font.Weight? = nil) -> some View {
        modifier(
            ScaledFont(
                size: style.size,
                weight: weight ?? style.defaultWeight,
                design: style.design,
                relativeTo: style.relativeTextStyle,
                maxScale: style.maxScale))
    }

    /// 供大型展示图标等少数非文本场景使用（大尺寸沿用 1.5× 封顶）。
    func scaledSymbol(size: CGFloat, weight: Font.Weight? = nil) -> some View {
        modifier(
            ScaledFont(
                size: size,
                weight: weight,
                design: nil,
                relativeTo: size >= 28 ? .largeTitle : .title3,
                maxScale: size >= 28 ? 1.5 : .infinity))
    }
}

private struct ScaledFont: ViewModifier {
    private let size: CGFloat
    private let weight: Font.Weight?
    private let design: Font.Design?
    private let maxScale: CGFloat
    @ScaledMetric private var scaledSize: CGFloat

    init(
        size: CGFloat,
        weight: Font.Weight?,
        design: Font.Design?,
        relativeTo textStyle: Font.TextStyle,
        maxScale: CGFloat
    ) {
        self.size = size
        self.weight = weight
        self.design = design
        self.maxScale = maxScale
        _scaledSize = ScaledMetric(wrappedValue: size, relativeTo: textStyle)
    }

    func body(content: Content) -> some View {
        let limit = maxScale.isFinite ? size * maxScale : .infinity
        return content.font(.system(size: min(scaledSize, limit), weight: weight, design: design))
    }
}
