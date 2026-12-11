//
//  RunModels.swift
//  WadosMAAShared
//
//  maa-remote 回给界面的几份列表：手动日常选项、今日计划、抄作业关卡与候选。
//

import Foundation

// MARK: - 手动日常

public struct RunChoices: Decodable, Sendable {
    public struct Choice: Decodable, Sendable, Hashable {
        public let label: String
        public let stage: String
        public let description: String
    }

    public let choices: [Choice]
    public let switches: [String]
    public let taskNames: [String: String]
    public let busy: String
    public let blackout: String
    /// 此刻开放的活动；没有活动、或旧版 maa-remote 没有这个键时是 nil。
    public let activity: Activity?

    /// `run choices` 的 `activity`（DEV_GUIDE §12）：名字、起止（北京时间 ISO）、首页前置的活动关。
    /// `endAt` 是关卡截止，`rewardEndAt` 是商店截止（旧版 maa-remote 没有）。
    public struct Activity: Decodable, Sendable, Hashable {
        public let name: String
        public let startAt: String
        public let endAt: String
        public let rewardEndAt: String?
        public let stages: [String]

        public var start: Date? { Self.parse(startAt) }
        public var end: Date? { Self.parse(endAt) }
        public var rewardEnd: Date? { rewardEndAt.flatMap(Self.parse) }

        private static func parse(_ text: String) -> Date? {
            let formatter = ISO8601DateFormatter()
            formatter.formatOptions = [.withInternetDateTime]
            return formatter.date(from: text)
        }

        enum CodingKeys: String, CodingKey {
            case name, stages
            case startAt = "start_at"
            case endAt = "end_at"
            case rewardEndAt = "reward_end_at"
        }
    }

    enum CodingKeys: String, CodingKey {
        case choices, switches, busy, blackout, activity
        case taskNames = "task_names"
    }
}

// MARK: - 今天两场的计划（`plan today`，DEV_GUIDE §12.1）

public struct TodayPlan: Decodable, Sendable {
    public struct Drop: Decodable, Sendable, Hashable {
        public let itemId: String
        public let name: String
        public let count: Int

        enum CodingKeys: String, CodingKey {
            case name, count
            case itemId = "item_id"
        }
    }

    public struct Session: Decodable, Sendable, Identifiable {
        public let phase: String
        public let name: String
        public let time: String
        public let enabled: Bool
        public let stage: String
        /// `auto`（按材料缺口自动定的）/ `discord`（手动选的，App 里选的也算）/ 空（默认关）。
        public let stageSource: String
        public let skip: Bool
        public let tasks: [String: Bool]
        public let drops: [Drop]
        public let fallbackStage: String
        public let choices: [RunChoices.Choice]

        public var id: String { phase }
        public var fight: Bool { tasks["fight"] ?? true }

        enum CodingKeys: String, CodingKey {
            case phase, name, time, enabled, stage, skip, tasks, drops, choices
            case stageSource = "stage_source"
            case fallbackStage = "fallback_stage"
        }
    }

    /// 本周剿灭合成玉进度（森空岛 + 自己打的帐，`maa_daily.annihilation_status()`）。
    public struct Annihilation: Decodable, Sendable, Equatable {
        public let current: Int
        public let total: Int
        /// 森空岛这份数据的同步时间（游戏登录时写入）；只靠自己的帐时是空串。
        public let syncedAt: String
        /// 今天这把已经拿到合成玉，今天不会再打。
        public let doneToday: Bool

        public var isFull: Bool { total > 0 && current >= total }

        public init(current: Int, total: Int, syncedAt: String, doneToday: Bool) {
            self.current = current
            self.total = total
            self.syncedAt = syncedAt
            self.doneToday = doneToday
        }

        enum CodingKeys: String, CodingKey {
            case current, total
            case syncedAt = "synced_at"
            case doneToday = "done_today"
        }
    }

    public let date: String
    public let sessions: [Session]
    public let taskNames: [String: String]
    /// 读不到进度，或后端还没有这个字段时是 nil。
    public let annihilation: Annihilation?

    enum CodingKeys: String, CodingKey {
        case date, sessions, annihilation
        case taskNames = "task_names"
    }
}

// MARK: - 自动抄作业

public struct CopilotStageRow: Decodable, Sendable, Identifiable, Hashable {
    public let stage: String
    public let code: String?
    public let nav: Bool?
    public let reason: String?
    public let status: String?
    public let statusText: String?
    /// 本地记账里有通关记录（MAA 打赢的或手动标的），可以撤销。旧版 maa-remote 没有这个键。
    public let ledgerCleared: Bool?
    /// `normal` / `ex` / `s`。旧版 maa-remote 没有这个键，用 `stageCategory` 读。
    public let category: String?

    public var id: String { stage }

    /// 优先用后端给的分组，缺失时按关卡名判断（和 `maa_copilot.stage_category` 同一规则）。
    public var stageCategory: String {
        if let category, ["normal", "ex", "s"].contains(category) { return category }
        let parts = stage.uppercased().split(separator: "-")
        guard parts.count == 3 else { return "normal" }
        switch parts[1] {
        case "EX": return "ex"
        case "S": return "s"
        default: return "normal"
        }
    }

    enum CodingKeys: String, CodingKey {
        case stage, code, nav, reason, status, category
        case statusText = "status_text"
        case ledgerCleared = "ledger_cleared"
    }
}

public struct CopilotStages: Decodable, Sendable {
    /// 当期活动只列 MAA 已能导航的关。
    public let stages: [CopilotStageRow]
    public let inActivity: Bool
    /// 当期还没适配、没列出来的关数；旧版 maa-remote 没有这个键。
    public let unadapted: Int?

    enum CodingKeys: String, CodingKey {
        case stages, unadapted
        case inActivity = "in_activity"
    }
}

public struct CopilotCandidate: Decodable, Sendable, Identifiable, Hashable {
    public let id: Int
    public let title: String?
    public let uploader: String?
    public let ratio: Double?
    public let gaps: [String]?
    public let softGaps: [String]?
    public let views: Int?
    public let ratingRatio: Double?
    public let perfect: Bool

    enum CodingKeys: String, CodingKey {
        case id, title, uploader, ratio, gaps, views, perfect
        case softGaps = "soft_gaps"
        case ratingRatio = "rating_ratio"
    }
}

public struct CopilotPreview: Decodable, Sendable {
    public let token: String
    public let stage: String
    public let modes: [String]?
    public let sanityCost: Int?
    public let bestId: Int?
    public let blocker: String?
    public let expiresAt: String?
    public let total: Int?
    public let candidates: [CopilotCandidate]

    enum CodingKeys: String, CodingKey {
        case token, stage, modes, blocker, total, candidates
        case sanityCost = "sanity_cost"
        case bestId = "best_id"
        case expiresAt = "expires_at"
    }
}

// MARK: - 手动抄作业

/// 作业里的一名干员及其练度状态。
public struct CopilotOperator: Decodable, Sendable, Identifiable, Hashable {
    public let name: String
    public let charId: String
    public let skinId: String
    /// `ok` / `gap` / `missing`。
    public let state: String
    public let gap: String

    public var id: String { charId.isEmpty ? name : charId }
    public var isMissing: Bool { state == "missing" }
    public var isGap: Bool { state == "gap" }

    public init(name: String, charId: String, skinId: String = "", state: String = "ok", gap: String = "") {
        self.name = name
        self.charId = charId
        self.skinId = skinId
        self.state = state
        self.gap = gap
    }

    enum CodingKeys: String, CodingKey {
        case name, state, gap
        case charId = "char_id"
        case skinId = "skin_id"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        name = try c.decode(String.self, forKey: .name)
        charId = try c.decodeIfPresent(String.self, forKey: .charId) ?? ""
        skinId = try c.decodeIfPresent(String.self, forKey: .skinId) ?? ""
        state = try c.decodeIfPresent(String.self, forKey: .state) ?? "ok"
        gap = try c.decodeIfPresent(String.self, forKey: .gap) ?? ""
    }
}

/// 手动模式里的一份作业（`copilot manual parse|match|stage` 回执）。`problem` 非空 = 不能打。
public struct CopilotManualJob: Decodable, Sendable, Identifiable, Hashable {
    public let id: Int
    public let title: String
    public let uploader: String?
    /// 关卡名，如 `DS-3`；对不上本机关卡时是作业里写的原文。
    public let stage: String
    /// `normal` / `raid`。
    public let modes: [String]
    /// 本期这关实际还要打的难度。
    public let runs: [String]?
    public let gaps: [String]?
    public let softGaps: [String]?
    public let perfect: Bool
    public let views: Int?
    public let problem: String?
    public let cleared: Bool?
    public let opers: [CopilotOperator]?

    public var usable: Bool { (problem ?? "").isEmpty }
    public var isRunnable: Bool { perfect && usable && cleared != true && !(runs ?? modes).isEmpty }
    public var raid: Bool { modes.contains("raid") }
    public var allGaps: [String] { (gaps ?? []) + (softGaps ?? []) }
    public var operatorList: [CopilotOperator] { opers ?? [] }

    enum CodingKeys: String, CodingKey {
        case id, title, uploader, stage, modes, runs, gaps, perfect, views, problem, cleared, opers
        case softGaps = "soft_gaps"
    }
}

public struct CopilotManualSet: Decodable, Sendable, Hashable {
    public let id: Int
    public let name: String
    public let creator: String?
    public let description: String?
}

/// 活动分区里的一关状态（网格格子的通关态与上次失败标记）。
public struct CopilotManualAreaStage: Decodable, Sendable, Identifiable, Hashable {
    public let stage: String
    /// `full` 普通、突袭都通（白标）、`normal` 普通已通（红标：突袭待补，或这关本来没有突袭）、`none` 未通。
    public let clearState: String
    public let lastFailed: Bool
    public let pending: [String]
    /// 这关有没有突袭要打；旧后端不给时按有突袭算。
    public let hasRaid: Bool

    public var id: String { stage }
    public var isFullCleared: Bool { clearState == "full" }
    public var isNormalCleared: Bool { clearState == "normal" }
    /// 这关本期已经打完：全通，或没有突袭的关普通已通。
    public var isCleared: Bool { isFullCleared || (isNormalCleared && !hasRaid) }

    enum CodingKeys: String, CodingKey {
        case stage, pending
        case clearState = "clear_state"
        case lastFailed = "last_failed"
        case hasRaid = "raid"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        stage = try c.decode(String.self, forKey: .stage)
        clearState = try c.decodeIfPresent(String.self, forKey: .clearState) ?? "none"
        lastFailed = try c.decodeIfPresent(Bool.self, forKey: .lastFailed) ?? false
        pending = try c.decodeIfPresent([String].self, forKey: .pending) ?? []
        hasRaid = try c.decodeIfPresent(Bool.self, forKey: .hasRaid) ?? true
    }
}

/// 当期活动的一个分区（普通 / EX / S）。
public struct CopilotManualArea: Decodable, Sendable, Identifiable, Hashable {
    public let key: String
    public let title: String
    public let done: Int
    public let todo: Int
    public let total: Int
    public let options: [String]
    public let stages: [CopilotManualAreaStage]

    public var id: String { key }

    enum CodingKeys: String, CodingKey {
        case key, title, done, todo, total, options, stages
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        key = try c.decode(String.self, forKey: .key)
        title = try c.decode(String.self, forKey: .title)
        total = try c.decodeIfPresent(Int.self, forKey: .total) ?? 0
        todo = try c.decodeIfPresent(Int.self, forKey: .todo) ?? 0
        done = try c.decodeIfPresent(Int.self, forKey: .done) ?? max(0, total - todo)
        options = try c.decodeIfPresent([String].self, forKey: .options) ?? []
        stages = try c.decodeIfPresent([CopilotManualAreaStage].self, forKey: .stages) ?? []
    }
}

/// 一个可选项：单份作业（`single`）或一张作业表（`list`）。
public struct CopilotManualOption: Decodable, Sendable, Identifiable, Hashable {
    public let key: String
    public let kind: String
    public let title: String
    public let set: CopilotManualSet?
    public let area: String?
    /// 开打前游戏要停的界面。
    public let screen: String
    public let jobs: [CopilotManualJob]
    /// 默认勾选的作业。
    public let selected: [Int]
    public let runsCount: Int?

    public var id: String { key }
    public var isList: Bool { kind == "list" }

    enum CodingKeys: String, CodingKey {
        case key, kind, title, set, area, screen, jobs, selected
        case runsCount = "runs_count"
    }
}

public struct CopilotManualPreview: Decodable, Sendable {
    public let token: String
    public let expiresAt: String?
    public let options: [CopilotManualOption]
    public let areas: [CopilotManualArea]?
    public let notes: [String]?
    /// 现在不能开打的原因；空串 = 能开打。
    public let blocker: String?
    public let cachedAt: String?

    enum CodingKeys: String, CodingKey {
        case token, options, areas, notes, blocker
        case expiresAt = "expires_at"
        case cachedAt = "cached_at"
    }
}

/// 单关候选回执（`POST /api/v1/copilot/manual/stage`）。
public struct CopilotManualStagePreview: Decodable, Sendable {
    public let token: String
    public let expiresAt: String?
    public let stage: String
    public let option: String
    public let jobs: [CopilotManualJob]
    public let notes: [String]?
    public let blocker: String?

    enum CodingKeys: String, CodingKey {
        case token, stage, option, jobs, notes, blocker
        case expiresAt = "expires_at"
    }
}
