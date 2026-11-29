import Foundation

// MARK: - Ride Report ("How it Rides", home-resort deep page)

struct RideReportResponse: Codable {
    let resortId: String
    let rideReport: RideReport?
    let alerts: [RideReportAlert]
    let outlook: [OutlookDay]

    enum CodingKeys: String, CodingKey {
        case resortId = "resort_id"
        case rideReport = "ride_report"
        case alerts
        case outlook
    }
}

struct RideReport: Codable {
    let surface: SurfaceInfo
    let verdict: String
    let factors: RideFactors
    let elevationLevel: String
    let timestamp: String

    enum CodingKeys: String, CodingKey {
        case surface, verdict, factors
        case elevationLevel = "elevation_level"
        case timestamp
    }
}

struct SurfaceInfo: Codable {
    let key: String
    let label: String
    /// 0 (best, powder) to 1 (wet) for the surface rail marker.
    let position: Double

    struct RailStop: Identifiable {
        let key: String
        let label: String
        var id: String { key }
    }

    /// The full rail, best to hardest, matching the backend scale.
    static let railStops: [RailStop] = [
        RailStop(key: "powder", label: "Powder"),
        RailStop(key: "packed_powder", label: "Packed Powder"),
        RailStop(key: "packed", label: "Packed"),
        RailStop(key: "granular", label: "Granular"),
        RailStop(key: "icy", label: "Icy"),
        RailStop(key: "wet", label: "Wet"),
    ]
}

struct RideFactors: Codable {
    let freshNonRefrozenCm: Double?
    let snowfall24hCm: Double?
    let hoursSinceLastSnowfall: Double?
    let hoursSinceFreezeThaw: Double?
    let currentlyWarming: Bool?
    let maxTempCelsius: Double?
    let windGustKmh: Double?
    let snowDepthCm: Double?
    let snowQuality: String?
    let snowScore: Int?

    enum CodingKeys: String, CodingKey {
        case freshNonRefrozenCm = "fresh_non_refrozen_cm"
        case snowfall24hCm = "snowfall_24h_cm"
        case hoursSinceLastSnowfall = "hours_since_last_snowfall"
        case hoursSinceFreezeThaw = "hours_since_freeze_thaw"
        case currentlyWarming = "currently_warming"
        case maxTempCelsius = "max_temp_celsius"
        case windGustKmh = "wind_gust_kmh"
        case snowDepthCm = "snow_depth_cm"
        case snowQuality = "snow_quality"
        case snowScore = "snow_score"
    }
}

struct RideReportAlert: Codable, Identifiable {
    let kind: String
    let text: String
    var id: String { kind + "|" + text }

    var systemImage: String {
        switch kind {
        case "wind": return "wind"
        case "freezing_level": return "thermometer.sun"
        case "melt": return "sun.max.fill"
        default: return "exclamationmark.triangle"
        }
    }
}

struct OutlookDay: Codable, Identifiable {
    let date: String
    /// Snowfall 16:00 previous day to 08:00 (the "tonight" block).
    let overnightCm: Double
    /// Snowfall 08:00 to 16:00.
    let daytimeCm: Double
    let totalCm: Double
    let tempMinC: Double?
    let tempMaxC: Double?
    let gustMaxKmh: Double?
    let freezingLevelMaxM: Double?
    let weatherCode: Int?

    var id: String { date }

    enum CodingKeys: String, CodingKey {
        case date
        case overnightCm = "overnight_cm"
        case daytimeCm = "daytime_cm"
        case totalCm = "total_cm"
        case tempMinC = "temp_min_c"
        case tempMaxC = "temp_max_c"
        case gustMaxKmh = "gust_max_kmh"
        case freezingLevelMaxM = "freezing_level_max_m"
        case weatherCode = "weather_code"
    }

    /// SF Symbol for the WMO weather code.
    var conditionSymbol: String {
        guard let code = weatherCode else { return "cloud" }
        switch code {
        case 0: return "sun.max.fill"
        case 1, 2: return "cloud.sun.fill"
        case 3: return "cloud.fill"
        case 45, 48: return "cloud.fog.fill"
        case 51, 53, 55, 56, 57: return "cloud.drizzle.fill"
        case 61, 63, 65, 66, 67, 80, 81, 82: return "cloud.rain.fill"
        case 71, 73, 75, 77, 85, 86: return "cloud.snow.fill"
        case 95, 96, 99: return "cloud.bolt.rain.fill"
        default: return "cloud"
        }
    }
}

// MARK: - Week Strips (discovery list rows)

struct WeekStripsResponse: Codable {
    let strips: [String: WeekStrip]
}

struct WeekStrip: Codable {
    let days: [WeekStripDay]

    var totalCm: Double { days.reduce(0) { $0 + $1.snowfallCm } }
    var maxGustKmh: Double? { days.compactMap(\.gustMaxKmh).max() }
}

struct WeekStripDay: Codable, Identifiable {
    let date: String
    let snowfallCm: Double
    let gustMaxKmh: Double?
    let tempMaxC: Double?
    let tempMinC: Double?
    let weatherCode: Int?

    var id: String { date }

    /// Rain (not snow) is the one non-snow signal allowed on a discovery
    /// strip: it changes where you would go. Gusts and temps stay off the
    /// rows; they belong to the resort page.
    var isRain: Bool {
        guard let code = weatherCode else { return false }
        return (51...67).contains(code) || (80...82).contains(code)
    }

    enum CodingKeys: String, CodingKey {
        case date
        case snowfallCm = "snowfall_cm"
        case gustMaxKmh = "gust_max_kmh"
        case tempMaxC = "temp_max_c"
        case tempMinC = "temp_min_c"
        case weatherCode = "weather_code"
    }
}
