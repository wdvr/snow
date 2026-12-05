import Foundation

// Shared by the iPhone app, the watch app and the watch complications.
// Foundation only: no UIKit/WatchKit types so every target compiles it.

/// One favorite resort as the watch shows it. Every condition value comes
/// straight from the backend summary; the watch never derives a verdict
/// (for example "no snow") from a depth on its own.
struct WatchResortSnapshot: Codable, Equatable, Identifiable, Sendable {
    let resortId: String
    var name: String
    var location: String
    var quality: String
    var snowScore: Int?
    var temperatureC: Double?
    var freshSnowCm: Double?
    var snowDepthCm: Double?
    var predictedSnow48hCm: Double?
    var updatedAt: Date?

    var id: String { resortId }

    var snowQuality: WatchSnowQuality { WatchSnowQuality(fromString: quality) }
}

/// What the iPhone sends to the watch, and what the watch keeps on disk.
struct WatchSyncPayload: Codable, Equatable, Sendable {
    static let currentVersion = 1
    static let contextKey = "watchSyncPayload"

    var version: Int = WatchSyncPayload.currentVersion
    /// Favorite resort ids, in the order the watch lists them before ranking.
    var favoriteIds: [String]
    var resorts: [WatchResortSnapshot]
    var units: WatchUnits
    var sentAt: Date
    /// The API the phone uses (staging on TestFlight), so the watch refreshes
    /// from the same backend. Nil means production.
    var apiBaseURL: String?

    /// Favorites ranked best snow first (backend quality, then fresh snow, then name).
    var rankedResorts: [WatchResortSnapshot] {
        let favorites = Set(favoriteIds)
        return resorts
            .filter { favorites.contains($0.resortId) }
            .sorted { lhs, rhs in
                if lhs.snowQuality.rank != rhs.snowQuality.rank {
                    return lhs.snowQuality.rank < rhs.snowQuality.rank
                }
                let lhsFresh = lhs.freshSnowCm ?? 0
                let rhsFresh = rhs.freshSnowCm ?? 0
                if lhsFresh != rhsFresh { return lhsFresh > rhsFresh }
                return lhs.name.localizedCaseInsensitiveCompare(rhs.name) == .orderedAscending
            }
    }

    /// True when the phone has nothing new to tell the watch (ignores `sentAt`).
    func hasSameContent(as other: WatchSyncPayload) -> Bool {
        version == other.version && favoriteIds == other.favoriteIds
            && resorts == other.resorts && units == other.units && apiBaseURL == other.apiBaseURL
    }

    /// Replaces condition values with fresher ones fetched by the watch, keeping
    /// the names and locations the phone sent. Resorts missing from `fresh` keep
    /// their cached values so the watch still works offline.
    func merging(fresh: [String: WatchConditionsUpdate], at date: Date) -> WatchSyncPayload {
        var copy = self
        copy.resorts = resorts.map { resort in
            guard let update = fresh[resort.resortId] else { return resort }
            // A cached batch can be older than what the watch already shows. Out-of-season
            // markers carry no measurement time (stamped at fetch), so they never block a reopening.
            if let new = update.updatedAt, let current = resort.updatedAt, new < current,
               resort.snowQuality != .outOfSeason { return resort }
            var updated = resort
            updated.quality = update.quality
            updated.snowScore = update.snowScore
            updated.temperatureC = update.temperatureC
            updated.freshSnowCm = update.freshSnowCm
            updated.snowDepthCm = update.snowDepthCm
            updated.predictedSnow48hCm = update.predictedSnow48hCm
            updated.updatedAt = update.updatedAt ?? date
            return updated
        }
        return copy
    }

    /// A payload from the phone, keeping any condition values the watch fetched
    /// itself that are newer than what the phone sent.
    func keepingNewerConditions(from previous: WatchSyncPayload?) -> WatchSyncPayload {
        // Readings from another backend (e.g. production before a switch to staging) don't carry over.
        guard let previous, previous.apiBaseURL == apiBaseURL else { return self }
        let cached = Dictionary(previous.resorts.map { ($0.resortId, $0) }, uniquingKeysWith: { first, _ in first })
        var copy = self
        copy.resorts = resorts.map { incoming in
            guard let old = cached[incoming.resortId], let oldDate = old.updatedAt else { return incoming }
            if let newDate = incoming.updatedAt, newDate >= oldDate { return incoming }
            var kept = old
            kept.name = incoming.name
            kept.location = incoming.location
            return kept
        }
        return copy
    }

    // MARK: Watch Connectivity encoding

    func applicationContext() throws -> [String: Any] {
        [Self.contextKey: try Self.encoder.encode(self)]
    }

    init(favoriteIds: [String], resorts: [WatchResortSnapshot], units: WatchUnits, sentAt: Date, apiBaseURL: String? = nil) {
        self.favoriteIds = favoriteIds
        self.resorts = resorts
        self.units = units
        self.sentAt = sentAt
        self.apiBaseURL = apiBaseURL
    }

    init?(applicationContext: [String: Any]) {
        guard let data = applicationContext[Self.contextKey] as? Data,
              let decoded = try? Self.decoder.decode(WatchSyncPayload.self, from: data),
              decoded.version == Self.currentVersion else {
            return nil
        }
        self = decoded
    }

    static let encoder: JSONEncoder = {
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .secondsSince1970
        return encoder
    }()

    static let decoder: JSONDecoder = {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .secondsSince1970
        return decoder
    }()
}

/// Condition values the watch fetches itself from the batch endpoint.
struct WatchConditionsUpdate: Equatable, Sendable {
    var quality: String
    var snowScore: Int? = nil
    var temperatureC: Double? = nil
    var freshSnowCm: Double? = nil
    var snowDepthCm: Double? = nil
    var predictedSnow48hCm: Double? = nil
    /// When the backend last measured these conditions, if it said.
    var updatedAt: Date? = nil
}

/// Messages the watch sends the phone with `sendMessage`.
enum WatchSyncMessage {
    static let requestKey = "request"
    static let requestSync = "sync"
}

struct WatchUnits: Codable, Equatable, Sendable {
    var fahrenheit: Bool = false
    var inches: Bool = false

    func temperature(_ celsius: Double?) -> String {
        guard let celsius else { return "--" }
        let value = fahrenheit ? celsius * 9 / 5 + 32 : celsius
        return "\(Int(value.rounded()))°"
    }

    /// Snow amount, or "--" when the backend sent no value. A missing value is
    /// never shown as 0: unknown depth is not the same as no snow.
    func snow(_ centimeters: Double?) -> String {
        guard let centimeters else { return "--" }
        if inches {
            return "\(Int((centimeters / 2.54).rounded()))\""
        }
        return "\(Int(centimeters.rounded()))cm"
    }
}

/// Backend `overall_quality` values, best first.
enum WatchSnowQuality: String, CaseIterable, Sendable {
    case champagnePowder = "champagne_powder"
    case powderDay = "powder_day"
    case excellent
    case great
    case good
    case decent
    case mediocre
    case poor
    case bad
    case horrible
    case outOfSeason = "out_of_season"
    case unknown

    init(fromString value: String) {
        switch value {
        case "fair": self = .decent
        case "slushy": self = .mediocre
        default: self = WatchSnowQuality(rawValue: value) ?? .unknown
        }
    }

    var rank: Int { Self.allCases.firstIndex(of: self) ?? Self.allCases.count }

    var displayName: String {
        switch self {
        case .champagnePowder: return "Champagne Powder"
        case .powderDay: return "Powder Day"
        case .excellent: return "Excellent"
        case .great: return "Great"
        case .good: return "Good"
        case .decent: return "Decent"
        case .mediocre: return "Mediocre"
        case .poor: return "Poor"
        case .bad: return "Bad"
        case .horrible: return "Not Skiable"
        case .outOfSeason: return "Out of Season"
        case .unknown: return "Unknown"
        }
    }

    var icon: String {
        switch self {
        case .champagnePowder: return "sparkles"
        case .powderDay: return "snowflake.circle"
        case .excellent: return "snowflake"
        case .great: return "cloud.snow"
        case .good: return "sun.max"
        case .decent: return "cloud.sun"
        case .mediocre: return "cloud"
        case .poor: return "cloud.sleet"
        case .bad: return "exclamationmark.triangle"
        case .horrible: return "xmark.octagon.fill"
        case .outOfSeason: return "calendar.badge.exclamationmark"
        case .unknown: return "questionmark.circle"
        }
    }
}

/// The watch's copy of the last payload, in the app group so the
/// complications read the same data as the watch app.
struct WatchSnapshotStore {
    static let appGroupId = "group.com.wouterdevriendt.snowtracker"
    static let storageKey = "watchSyncPayload"
    /// After this long without a refresh the watch labels the data as old.
    static let staleInterval: TimeInterval = 6 * 60 * 60

    let defaults: UserDefaults

    init(defaults: UserDefaults? = UserDefaults(suiteName: WatchSnapshotStore.appGroupId)) {
        self.defaults = defaults ?? .standard
    }

    func load() -> WatchSyncPayload? {
        guard let data = defaults.data(forKey: Self.storageKey) else { return nil }
        return try? WatchSyncPayload.decoder.decode(WatchSyncPayload.self, from: data)
    }

    func save(_ payload: WatchSyncPayload) {
        guard let data = try? WatchSyncPayload.encoder.encode(payload) else { return }
        defaults.set(data, forKey: Self.storageKey)
    }

    static func isStale(_ resort: WatchResortSnapshot, now: Date = Date()) -> Bool {
        guard let updatedAt = resort.updatedAt else { return true }
        return now.timeIntervalSince(updatedAt) > staleInterval
    }
}

enum WatchDateParsing {
    /// Parses the backend's `last_updated` (ISO 8601, with or without
    /// fractional seconds or a time zone; no zone means UTC).
    static func parse(_ value: String?) -> Date? {
        guard let value, !value.isEmpty else { return nil }
        for formatter in isoFormatters {
            if let date = formatter.date(from: value) { return date }
        }
        for formatter in plainFormatters {
            if let date = formatter.date(from: value) { return date }
        }
        return nil
    }

    private static let isoFormatters: [ISO8601DateFormatter] = {
        let fractional = ISO8601DateFormatter()
        fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let whole = ISO8601DateFormatter()
        whole.formatOptions = [.withInternetDateTime]
        return [fractional, whole]
    }()

    private static let plainFormatters: [DateFormatter] = {
        ["yyyy-MM-dd'T'HH:mm:ss.SSSSSS", "yyyy-MM-dd'T'HH:mm:ss.SSS", "yyyy-MM-dd'T'HH:mm:ss"].map { format in
            let formatter = DateFormatter()
            formatter.locale = Locale(identifier: "en_US_POSIX")
            formatter.timeZone = TimeZone(identifier: "UTC")
            formatter.dateFormat = format
            return formatter
        }
    }()
}
